"""Focused regressions for #1653 receipts, audit decisions, and isolation."""
from __future__ import annotations

import asyncio
import importlib.util
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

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


def _bounded_replay_receipt():
    bars = _bars(60)
    return build_candidate_decision_evidence(
        live_strategy_id=913,
        candidate_time=bars[-1]["timestamp"],
        action="Sell", reason="entry_short", source_bars=bars,
        strategy_parameters={"fast_ema": 9, "slow_ema": 33}, base_timeframe="1m",
    )


def _exact_replay_strategy(candidate_time, action=None):
    target = pd.Timestamp(candidate_time)
    if target.tzinfo is not None:
        target = target.tz_convert(None)

    def generate_signals(data, _parameters):
        frame = data["1m"] if isinstance(data, dict) else data
        signals = pd.DataFrame(
            {"entry_long": False, "entry_short": False}, index=frame.index
        )
        if action == "Buy":
            signals.loc[target, "entry_long"] = True
        elif action == "Sell":
            signals.loc[target, "entry_short"] = True
        return signals

    return SimpleNamespace(required_timeframes=["1m"], generate_signals=generate_signals)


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


def test_evidence_retention_purge_is_bounded_and_failure_isolated(caplog):
    class Session:
        def __init__(self):
            self.calls = []
            self.commits = 0
            self.nested_transactions = 0

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def begin_nested(self):
            self.nested_transactions += 1
            return nullcontext()

        def execute(self, statement, params):
            sql = str(statement)
            self.calls.append((sql, params))
            if "DELETE FROM live_signal_decisions" in sql:
                raise RuntimeError("purge lock timeout")

        def commit(self):
            self.commits += 1

    session = Session()

    assert persist_candidate_decision_evidence(lambda: session, _receipt())
    assert session.commits == 1
    assert session.nested_transactions == 1
    assert len(session.calls) == 4
    # #2191: the whole receipt transaction is time-bounded before the INSERT.
    timeout_sql, timeout_params = session.calls[0]
    assert "set_config('statement_timeout'" in timeout_sql
    assert "set_config('lock_timeout'" in timeout_sql
    assert timeout_params == {"statement_timeout": "3s", "lock_timeout": "1s"}
    assert "INSERT INTO live_signal_decisions" in session.calls[1][0]
    lock_sql, lock_params = session.calls[2]
    assert "SET LOCAL lock_timeout" in lock_sql
    assert lock_params == {}
    purge_sql, purge_params = session.calls[3]
    assert "captured_at" in purge_sql
    assert "LIMIT :purge_batch_size" in purge_sql
    assert "FOR UPDATE SKIP LOCKED" in purge_sql
    assert purge_params == {"retention_days": 90, "purge_batch_size": 1000}
    assert "candidate_decision_evidence_retention_purge_failed" in caplog.text
    assert "candidate_decision_evidence_persist_failed" not in caplog.text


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


def test_candidate_replay_accepts_fingerprint_keyed_reconstruction_mapping():
    post_market = _load_post_market()
    first = _receipt()
    second = build_candidate_decision_evidence(
        live_strategy_id=913,
        candidate_time=datetime(2026, 8, 26, 14, 40, tzinfo=timezone.utc),
        action="Buy", reason="entry_long", source_bars=_bars(),
        strategy_parameters={"fast_ema": 10, "slow_ema": 33}, base_timeframe="1m",
    )
    records = [
        {
            **first,
            "candidate_time": first["candidate"]["candidate_time"],
            "action": first["candidate"]["action"],
        },
        {
            **second,
            "candidate_time": second["candidate"]["candidate_time"],
            "action": second["candidate"]["action"],
        },
    ]
    # Reverse mapping insertion order. Positional coupling would compare the
    # first receipt with the second candidate's different parameter snapshot.
    reconstructed = {
        second["decision_fingerprint"]: {
            "source_window": second["source_window"],
            "strategy_snapshot": second["strategy_snapshot"],
        },
        first["decision_fingerprint"]: {
            "source_window": first["source_window"],
            "strategy_snapshot": first["strategy_snapshot"],
        },
    }

    status, _detail = post_market.assess_candidate_decision_replay(
        records,
        [{"time": first["candidate"]["candidate_time"], "action": "Sell"}],
        reconstructed,
    )

    assert status == "decision_replay_match"


def test_terminal_order_receipt_matching_never_cross_associates_same_day_candidates():
    post_market = _load_post_market()
    first = _receipt()
    second = build_candidate_decision_evidence(
        live_strategy_id=913,
        candidate_time=datetime(2026, 8, 26, 14, 40, tzinfo=timezone.utc),
        action="Buy", reason="entry_long", source_bars=_bars(),
        strategy_parameters={"fast_ema": 9, "slow_ema": 33}, base_timeframe="1m",
    )
    # Deliberately reverse reconstruction insertion order relative to records.
    # Correlation must use the immutable fingerprint, never list position.
    reconstructed = {
        second["decision_fingerprint"]: {
            "source_window": second["source_window"],
            "strategy_snapshot": second["strategy_snapshot"],
            "exact_replayed_entries": [],
        },
        first["decision_fingerprint"]: {
            "source_window": first["source_window"],
            "strategy_snapshot": first["strategy_snapshot"],
            "exact_replayed_entries": [{
                "time": first["candidate"]["candidate_time"], "action": "Sell",
            }],
        },
    }
    status, detail = post_market.assess_terminal_order_receipts(
        [{"status": "Discarded", "decision_fingerprint": second["decision_fingerprint"]}],
        [first, second],
        reconstructed,
    )
    assert status == "decision_replay_mismatch"
    assert second["decision_fingerprint"][:12] in detail


def test_terminal_order_without_fingerprint_is_historical_reconstruction_gap():
    post_market = _load_post_market()
    status, detail = post_market.assess_terminal_order_receipts(
        [{"status": "Unknown", "decision_fingerprint": None}], [_receipt()], None,
    )
    assert status == "historical_reconstruction_gap"
    assert "no candidate decision fingerprint" in detail


def test_terminal_order_receipt_matching_assesses_every_outcome():
    post_market = _load_post_market()
    receipt = _receipt()
    reconstructed = {receipt["decision_fingerprint"]: {
        "source_window": receipt["source_window"],
        "strategy_snapshot": receipt["strategy_snapshot"],
        "exact_replayed_entries": [{
            "time": receipt["candidate"]["candidate_time"], "action": "Sell",
        }],
    }}

    status, detail = post_market.assess_terminal_order_receipts(
        [
            {"status": "Discarded", "decision_fingerprint": receipt["decision_fingerprint"]},
            {"status": "Unknown", "decision_fingerprint": None},
        ],
        [receipt],
        reconstructed,
    )

    assert status == "historical_reconstruction_gap"
    assert "outcome 1" in detail and "decision_replay_match" in detail
    assert "outcome 2" in detail and "no candidate decision fingerprint" in detail


def test_terminal_replay_ignores_full_history_false_match(monkeypatch):
    post_market = _load_post_market()
    receipt = _bounded_replay_receipt()
    monkeypatch.setattr(
        post_market,
        "_load_strategy_for_exact_candidate_replay",
        lambda _strategy_type_id: _exact_replay_strategy(
            receipt["candidate"]["candidate_time"], action=None
        ),
    )
    reconstructed = post_market.reconstruct_candidate_decision_inputs(
        [receipt],
        _bars(60),
        receipt["strategy_snapshot"]["parameters"],
        "1m",
        strategy_type_id="synthetic",
    )
    broad_entries = [{
        "time": receipt["candidate"]["candidate_time"], "action": "Sell",
    }]
    broad_status, _ = post_market.assess_candidate_decision_replay(
        [{
            **receipt,
            "candidate_time": receipt["candidate"]["candidate_time"],
            "action": "Sell",
        }],
        broad_entries,
        reconstructed,
    )
    assert broad_status == "decision_replay_match"

    status, _detail = post_market.assess_terminal_order_receipts(
        [{"status": "Discarded", "decision_fingerprint": receipt["decision_fingerprint"]}],
        [receipt],
        reconstructed,
    )
    assert status == "decision_replay_mismatch"


def test_terminal_replay_matches_true_exact_bounded_frame(monkeypatch):
    post_market = _load_post_market()
    receipt = _bounded_replay_receipt()
    monkeypatch.setattr(
        post_market,
        "_load_strategy_for_exact_candidate_replay",
        lambda _strategy_type_id: _exact_replay_strategy(
            receipt["candidate"]["candidate_time"], action="Sell"
        ),
    )
    reconstructed = post_market.reconstruct_candidate_decision_inputs(
        [receipt],
        _bars(60),
        receipt["strategy_snapshot"]["parameters"],
        "1m",
        strategy_type_id="synthetic",
    )

    status, _detail = post_market.assess_terminal_order_receipts(
        [{"status": "Unknown", "decision_fingerprint": receipt["decision_fingerprint"]}],
        [receipt],
        reconstructed,
    )
    assert status == "decision_replay_match"


def test_exact_replay_reuses_executor_resampling_and_completed_bucket_contract():
    root = Path(__file__).resolve().parents[2]
    source = (root / "scripts" / "post_market_audit.py").read_text()

    assert "StrategyExecutor._RESAMPLE_AGG" in source
    assert "StrategyExecutor._TF_TO_OFFSET" in source
    assert "_drop_incomplete_trailing_bucket(" in source
    assert "_TF_MINUTES.get(" in source


def test_receipt_loader_follows_order_fingerprint_across_mt_day_boundary():
    post_market = _load_post_market()
    receipt = _receipt()
    previous_day_time = datetime(2026, 8, 26, 23, 59, tzinfo=timezone.utc)

    class Result:
        @staticmethod
        def fetchall():
            return [(
                913,
                previous_day_time,
                "Sell",
                receipt["decision_fingerprint"],
                receipt["source_bars"],
                receipt["source_window"],
                receipt["strategy_snapshot"],
                receipt["candidate"],
            )]

    class DB:
        def execute(self, statement, params):
            assert "decision_fingerprint IN" in str(statement)
            assert params["linked_fingerprints"] == [receipt["decision_fingerprint"]]
            return Result()

    by_strategy, error = post_market.load_candidate_decision_evidence(
        DB(),
        datetime(2026, 8, 27).date(),
        [receipt["decision_fingerprint"]],
    )

    assert error is None
    assert by_strategy[913][0]["candidate_time"] == previous_day_time
    assert by_strategy[913][0]["decision_fingerprint"] == receipt["decision_fingerprint"]


def test_v5211_migration_links_orders_to_receipts_without_blocking_legacy_rows():
    root = Path(__file__).resolve().parents[2]
    migration = (
        root / "engine" / "migrations" / "v5.2.11_live_signal_order_link.sql"
    ).read_text()

    assert "ADD COLUMN IF NOT EXISTS decision_fingerprint CHAR(64)" in migration
    assert "decision_fingerprint IS NULL" in migration
    assert "^[0-9a-f]{64}$" in migration
    assert "idx_live_orders_strategy_decision_fingerprint" in migration
    assert "live_strategy_id, decision_fingerprint" in migration
    assert "idx_live_signal_decisions_captured_at" in migration
    assert "live_signal_decisions (captured_at, id)" in migration
    assert "BEGIN;" not in migration and "COMMIT;" not in migration
    assert "SET lock_timeout = '3s'" in migration
    assert "RESET lock_timeout" in migration
    assert "CHECK (" in migration and "NOT VALID" in migration
    assert "VALIDATE CONSTRAINT live_orders_decision_fingerprint_hex" in migration
    assert migration.count("CREATE INDEX CONCURRENTLY IF NOT EXISTS") == 2
    assert "\\set ON_ERROR_STOP on" in migration
    assert migration.count("\\gexec") == 2
    assert migration.count("DROP INDEX CONCURRENTLY %I.%I") == 2
    assert migration.count("AND NOT index_state.indisvalid") == 2
    assert migration.count("AND index_state.indisvalid") == 2
    assert migration.count("AND index_state.indisready") == 2
    assert "absent, invalid, or not ready" in migration


def test_order_writer_and_audit_query_carry_exact_decision_fingerprint():
    root = Path(__file__).resolve().parents[2]
    executor_source = (root / "engine" / "src" / "live" / "executor.py").read_text()
    model_source = (root / "engine" / "src" / "database" / "models.py").read_text()
    audit_source = (root / "scripts" / "post_market_audit.py").read_text()

    insert = executor_source.split("INSERT INTO live_orders", 1)[1].split(
        "RETURNING id", 1
    )[0]
    assert "decision_fingerprint" in insert
    assert ":decision_fingerprint" in insert
    assert "decision_fingerprint: Mapped[Optional[str]]" in model_source
    order_query = audit_source.split("SELECT lo.live_strategy_id", 1)[1].split(
        "FROM live_orders lo", 1
    )[0]
    assert "lo.decision_fingerprint" in order_query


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


# #2143/#2151 dispatch gates read the real-prop-account fields directly.
_NOT_APEX_EVAL = dict(
    has_real_prop_account=False, follower_accounts=[], real_firm=None,
    real_account_status=None, real_apex_trail_type=None,
)


def _zero_quantity_strategy():
    return SimpleNamespace(
        id=913, live_quantity=0, contract_size=0, **_NOT_APEX_EVAL
    )


def _dispatch_strategy():
    return SimpleNamespace(
        id=913,
        winner_name="ReceiptSafety",
        strategy_type_id="micro_scalp",
        instrument_id="GC.v.0",
        live_instrument_id=None,
        broker_account_name="SimCT-Bulenox-2",
        follower_accounts=[],
        follower_firms=[],
        has_real_prop_account=False,
        real_firm=None,
        real_account_status=None,
        real_apex_trail_type=None,
        tick_size=0.1,
        contract_size=1,
        live_quantity=None,
        parameters={"sl_ticks": 8, "tp_ticks": 16, "base_timeframe": "1m"},
        current_position=0,
        last_signal_time=None,
        last_trade_date=None,
        entries_today=0,
    )


def _dispatch_subject(executor):
    subject = executor.StrategyExecutor.__new__(executor.StrategyExecutor)
    subject.broker = "tradovate"
    subject._in_cme_maintenance_halt = lambda: False
    subject._candidate_evidence_tasks = set()
    subject._execute_tradovate = AsyncMock(
        return_value=SimpleNamespace(status="Filled", error=None, order_id=42)
    )
    subject._check_firm_news_lockout = MagicMock(return_value=None)
    subject._save_strategy_state = MagicMock(return_value=None)
    subject._record_order = MagicMock(return_value=999)
    subject._notify_trade = AsyncMock(return_value=None)
    subject._pending_orders = []
    subject.md_feed = SimpleNamespace(
        get_bars=MagicMock(return_value=pd.DataFrame([{
            "Open": 2350.0,
            "High": 2351.0,
            "Low": 2349.0,
            "Close": 2350.5,
        }]))
    )
    return subject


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


@pytest.mark.asyncio
async def test_send_order_now_hands_receipt_to_background_writer_without_waiting(
    monkeypatch,
):
    """#2191: fire-and-forget on the dedicated writer pool; never awaited."""
    import threading

    executor = _executor_module()
    assert not hasattr(executor, "CANDIDATE_EVIDENCE_MAX_IN_FLIGHT")
    subject = executor.StrategyExecutor.__new__(executor.StrategyExecutor)
    subject._in_cme_maintenance_halt = lambda: False
    subject._candidate_evidence_tasks = set()
    schedule_results = []
    schedule = subject._schedule_candidate_evidence_write

    def record_schedule_result(candidate_evidence):
        result = schedule(candidate_evidence)
        schedule_results.append(result)
        return result

    subject._schedule_candidate_evidence_write = record_schedule_result
    evidence = _receipt()
    signal = {
        "action": "Sell",
        "reason": "entry_short",
        "_candidate_decision_evidence": evidence,
    }
    release_writer = threading.Event()
    writer_started = threading.Event()
    calls = []

    def persist(factory, candidate_evidence, *, logger):
        writer_started.set()
        assert threading.current_thread().name.startswith("candidate-evidence")
        release_writer.wait(timeout=5)
        calls.append((factory, candidate_evidence, logger))
        return True

    monkeypatch.setattr(executor, "persist_candidate_decision_evidence", persist)

    try:
        await asyncio.wait_for(
            subject._send_order_now(_zero_quantity_strategy(), signal), timeout=0.1
        )
        for _ in range(200):  # yield to the loop; never block it
            if writer_started.is_set():
                break
            await asyncio.sleep(0.005)
        assert writer_started.is_set()
        assert len(schedule_results) == 1
        task = schedule_results[0]
        assert isinstance(task, asyncio.Task)
        assert not task.done()
        assert calls == []
        assert "_candidate_decision_evidence" not in signal
    finally:
        release_writer.set()
    assert await asyncio.wait_for(task, timeout=2.0) is True
    await asyncio.sleep(0)

    assert calls == [
        (executor.candidate_evidence_session_factory, evidence, executor.log)
    ]
    assert subject._candidate_evidence_tasks == set()


@pytest.mark.asyncio
async def test_background_writer_exception_is_isolated_and_task_is_cleaned(
    monkeypatch, caplog,
):
    executor = _executor_module()
    monkeypatch.setattr(executor, "CANDIDATE_EVIDENCE_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(executor, "CANDIDATE_EVIDENCE_RETRY_BASE_S", 0.001)
    subject = executor.StrategyExecutor.__new__(executor.StrategyExecutor)
    subject._in_cme_maintenance_halt = lambda: False
    subject._candidate_evidence_tasks = set()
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

    await subject._send_order_now(_zero_quantity_strategy(), signal)
    tasks = list(subject._candidate_evidence_tasks)
    await asyncio.gather(*tasks, return_exceptions=True)
    await asyncio.sleep(0)

    assert "candidate_decision_evidence_write_attempt_error" in caplog.text
    assert "candidate_decision_evidence_abandoned" in caplog.text
    assert "reason=retries_exhausted" in caplog.text
    assert "zero_quantity" in caplog.text
    assert subject._candidate_evidence_tasks == set()


@pytest.mark.asyncio
async def test_backlog_ceiling_loudly_abandons_receipt_but_preserves_order_link(
    monkeypatch, caplog,
):
    executor = _executor_module()
    subject = _dispatch_subject(executor)
    strategy = _dispatch_strategy()
    evidence = _receipt()
    signal = {
        "action": "Sell",
        "reason": "entry_short",
        "_candidate_decision_evidence": evidence,
    }
    queue_blocker = asyncio.create_task(asyncio.Event().wait())
    subject._candidate_evidence_tasks.add(queue_blocker)
    schedule_results = []
    schedule = subject._schedule_candidate_evidence_write

    def record_schedule_result(candidate_evidence):
        result = schedule(candidate_evidence)
        schedule_results.append(result)
        return result

    subject._schedule_candidate_evidence_write = record_schedule_result
    monkeypatch.setattr(executor, "CANDIDATE_EVIDENCE_MAX_PENDING", 1)
    monkeypatch.setattr(
        executor,
        "persist_candidate_decision_evidence",
        lambda *_args, **_kwargs: pytest.fail("full backlog must not launch a writer"),
    )

    try:
        await subject._send_order_now(strategy, signal)
    finally:
        queue_blocker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queue_blocker

    assert schedule_results == [None]
    assert subject._execute_tradovate.await_count == 1
    assert subject._record_order.call_count == 1
    _, kwargs = subject._record_order.call_args
    assert kwargs["decision_fingerprint"] == evidence["decision_fingerprint"]
    assert "candidate_decision_evidence_abandoned" in caplog.text
    assert "reason=backlog_full" in caplog.text
    assert "candidate_decision_evidence_dropped_inflight_full" not in caplog.text


@pytest.mark.asyncio
async def test_writer_schedule_failure_cannot_block_broker_dispatch(caplog):
    executor = _executor_module()
    subject = _dispatch_subject(executor)
    strategy = _dispatch_strategy()
    evidence = _receipt()
    subject._schedule_candidate_evidence_write = MagicMock(
        side_effect=RuntimeError("task creation failed")
    )

    await subject._send_order_now(strategy, {
        "action": "Sell",
        "reason": "entry_short",
        "_candidate_decision_evidence": evidence,
    })

    assert subject._execute_tradovate.await_count == 1
    _, kwargs = subject._record_order.call_args
    assert kwargs["decision_fingerprint"] == evidence["decision_fingerprint"]
    assert "candidate_decision_evidence_schedule_failed" in caplog.text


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
    assert "asyncio.to_thread(" in source
    assert "persist_candidate_decision_evidence," in source
