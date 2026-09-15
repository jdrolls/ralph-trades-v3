"""Focused producer tests for the corrected economic epoch (#1899)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

import firm_score_worker as worker


class _Result:
    def __init__(self, scalar_value=None, row=None):
        self._scalar_value = scalar_value
        self._row = row

    def scalar(self):
        return self._scalar_value

    def fetchone(self):
        return self._row


class _DB:
    def __init__(self, epoch_model=None):
        self.calls = []
        self.epoch_model = epoch_model or worker.FIRM_ECONOMIC_EVALUATION_VERSION

    def execute(self, statement, params=None):
        sql = str(statement)
        self.calls.append((sql, params or {}))
        if "FROM economic_model_epochs e" in sql:
            return _Result(row=(7, worker.TARGET_EPOCH_OBJECTIVE_IDENTITY,
                                self.epoch_model, "round-trip-cost/v2",
                                "explicit-baseline-fill/v2",
                                worker.FIRM_SIMULATION_CONTRACT_VERSION,
                                "abc123", "target-snapshot", "target-hash",
                                datetime(2026, 9, 14, tzinfo=timezone.utc)))
        if "FROM economic_model_epoch_current_state" in sql:
            return _Result(row=(7, worker.TARGET_EPOCH_OBJECTIVE_IDENTITY))
        if "INSERT INTO winner_economic_evaluations" in sql:
            return _Result(8)
        return _Result()


def _supported_result():
    return {
        "winner_mode": "pa",
        "strategy_contracts": 1.0,
        "trade_count": 42,
        "pa_economic_score": 650.0,
        "simulation_contract": {
            "simulation_contract_version": worker.FIRM_SIMULATION_CONTRACT_VERSION,
            "cash_lifecycle": {
                "supported": True,
                "firm": "tradeify",
                "product": "select",
                "plan": "flex-5-day-post-2026-09-01",
                "phase": "funded",
                "rule_version": "tradeify-select-flex-2026-09-01-v1",
                "effective_date": "2026-09-01",
            },
        },
        "pa_cash_lifecycle": {
            "supported": True,
            "firm": "tradeify",
            "product": "select",
            "plan": "flex-5-day-post-2026-09-01",
            "rule_version": "tradeify-select-flex-2026-09-01-v1",
            "account_size": 50000,
            "observation_horizon_days": 90,
            "complete_count": 4,
            "censored_or_unsupported_count": 1,
            "mean_gross_withdrawals": 800.0,
            "mean_received_cash": 750.0,
            "mean_transfer_costs": 10.0,
            "mean_incremental_prop_costs": 100.0,
            "mean_net_cash": 650.0,
            "net_cash_distribution": [-100.0, 300.0, 900.0, 1500.0],
        },
        "pa_cash_lifecycle_starts": tuple(
            {"data_censored": False, "ledger": []} for _ in range(4)
        ),
    }


def test_supported_result_publishes_exact_append_only_epoch_and_evaluation(monkeypatch):
    monkeypatch.setenv("RALPH_CODE_REVISION", "abc123")
    db = _DB()
    execution = {
        "identity_hash": "execution-hash",
        "cost": {"version": "round-trip-cost/v2"},
        "fill": {"version": "explicit-baseline-fill/v2"},
    }
    publication = worker.insert_economic_evaluation(
        db, "00000000-0000-0000-0000-000000000001", "tradeify", 50000,
        _supported_result(), datetime(2026, 9, 14, tzinfo=timezone.utc), execution,
        {
            "dataset_hash": "dataset-hash",
            "rows": 123,
            "start": "2026-01-01T00:00:00+00:00",
            "path": "/host-a/private/data.parquet",
        },
    )

    assert len(db.calls) == 2
    combined_sql = "\n".join(call[0] for call in db.calls)
    assert "FROM economic_model_epochs e" in combined_sql
    assert "INSERT INTO winner_economic_evaluations" in combined_sql
    assert "INSERT INTO economic_evaluation_attempts" in combined_sql
    assert "data_as_of, evaluated_at, available_at," in combined_sql
    assert "UPDATE live_strategies" not in combined_sql
    assert "UPDATE prop_farm_accounts" not in combined_sql
    evaluation = db.calls[1][1]
    assert evaluation["available_at"] == evaluation["evaluated_at"]
    assert evaluation["stage"] == "fresh_pa_conditional"
    assert evaluation["source_revision"] == "abc123"
    assert evaluation["data_start_at"] == "2026-01-01T00:00:00+00:00"
    assert evaluation["net_received_cash"] == 650.0
    assert evaluation["account_withdrawal_debits"] == 800.0
    assert evaluation["evaluation_fees"] == 0.0
    assert evaluation["activation_fees"] == 0.0
    assert evaluation["renewal_fees"] == 0.0
    assert evaluation["payout_fees"] == 10.0
    assert evaluation["total_fees"] == 110.0
    assert evaluation["expected_purchase_outlay"] == 0.0
    assert evaluation["effective_sample_size"] == 2.0
    assert evaluation["integrity_status"] == "partial"
    assert evaluation["objective_identity"] == "pa:net_received_cash:v1"
    assert evaluation["optimization_mode"] == "pa"
    assert evaluation["product_rule_version"] == "tradeify-select-flex-2026-09-01-v1"
    assert publication["publication_status"] == "deferred"


def test_evaluation_key_isolated_by_operator_target_epoch():
    result = _supported_result()
    arguments = (
        "00000000-0000-0000-0000-000000000001", "tradeify", 50000,
        result, datetime(2026, 9, 14, tzinfo=timezone.utc),
        {"identity_hash": "execution-hash"}, "dataset-hash",
    )
    first = worker.economic_evaluation_key(*arguments, "epoch-a", "revision")
    second = worker.economic_evaluation_key(*arguments, "epoch-b", "revision")
    assert first != second


def test_future_target_epoch_is_accepted_only_with_exact_producer_contract(monkeypatch):
    monkeypatch.setattr(worker, "current_source_revision", lambda: "future-revision")

    class EpochDB:
        def execute(self, statement, params=None):
            assert (params or {})["epoch_key"] == "future-epoch-b"
            return _Result(row=(
                42,
                worker.TARGET_EPOCH_OBJECTIVE_IDENTITY,
                worker.FIRM_ECONOMIC_EVALUATION_VERSION,
                worker.TARGET_COST_MODEL_VERSION,
                worker.TARGET_FILL_MODEL_VERSION,
                worker.FIRM_SIMULATION_CONTRACT_VERSION,
                "future-revision",
                "snapshot-b",
                "hash-b",
                datetime(2026, 9, 15, tzinfo=timezone.utc),
            ))

    assert worker.resolve_target_epoch(EpochDB(), "future-epoch-b") == 42


def test_unsupported_lifecycle_is_not_published_as_zero_evidence():
    result = _supported_result()
    result["pa_cash_lifecycle"] = {
        "supported": False,
        "unsupported_reason": "product rules unavailable",
    }
    db = _DB()
    with pytest.raises(RuntimeError, match="unsupported"):
        worker.insert_economic_evaluation(
            db, "w", "mffu", 50000, result, None, None, None
        )
    assert db.calls == []


def test_failure_retry_key_is_stable_when_error_detail_changes():
    db = _DB()
    worker.record_economic_failure(
        db, "winner-1", "tradeify", 50000, "transient timeout after 10s",
        optimization_mode="pa",
    )
    first = db.calls[-1][1]
    worker.record_economic_failure(
        db, "winner-1", "tradeify", 50000, "transient timeout after 30s",
        optimization_mode="pa",
    )
    second = db.calls[-1][1]
    assert first["attempt_key"] == second["attempt_key"]
    assert first["reason"] != second["reason"]


def test_missing_dataset_identity_or_complete_distribution_fails_closed(monkeypatch):
    monkeypatch.setenv("RALPH_CODE_REVISION", "abc123")
    execution = {
        "identity_hash": "execution-hash",
        "cost": {"version": "round-trip-cost/v2"},
        "fill": {"version": "explicit-baseline-fill/v2"},
    }
    with pytest.raises(RuntimeError, match="dataset_hash"):
        worker.insert_economic_evaluation(
            _DB(), "00000000-0000-0000-0000-000000000001", "tradeify", 50000,
            _supported_result(), datetime(2026, 9, 14, tzinfo=timezone.utc),
            execution, {},
        )
    result = _supported_result()
    result["pa_cash_lifecycle"]["complete_count"] = 0
    result["pa_cash_lifecycle"]["net_cash_distribution"] = []
    with pytest.raises(RuntimeError, match="finite complete-start distribution"):
        worker.insert_economic_evaluation(
            _DB(), "00000000-0000-0000-0000-000000000001", "tradeify", 50000,
            result, datetime(2026, 9, 14, tzinfo=timezone.utc), execution,
            {"dataset_hash": "dataset-hash", "start": "2026-01-01T00:00:00Z"},
        )


def test_producer_rejects_changed_model_identity_for_prepared_epoch(monkeypatch):
    monkeypatch.setenv("RALPH_CODE_REVISION", "abc123")
    execution = {
        "identity_hash": "execution-hash",
        "cost": {"version": "round-trip-cost/v2"},
        "fill": {"version": "explicit-baseline-fill/v2"},
    }
    with pytest.raises(RuntimeError, match="identity"):
        worker.insert_economic_evaluation(
            _DB(epoch_model="stale-model"),
            "00000000-0000-0000-0000-000000000001", "tradeify", 50000,
            _supported_result(), datetime(2026, 9, 14, tzinfo=timezone.utc),
            execution, {"dataset_hash": "dataset-hash", "start": "2026-01-01T00:00:00Z"},
        )


def test_deferred_attempt_is_recorded_under_explicit_target_before_success(monkeypatch):
    monkeypatch.setenv("RALPH_CODE_REVISION", "abc123")
    db = _DB()
    publication = worker.record_economic_failure(
        db, "00000000-0000-0000-0000-000000000001", "tradeify", 50000,
        "Ineligible equity-path data", worker.FIRM_SCORE_EPOCH, "pa",
    )
    assert publication["epoch_id"] == 7
    attempt = db.calls[-1][1]
    assert attempt["status"] == "deferred"
    assert attempt["optimization_mode"] == "pa"

def test_evaluation_and_snapshot_identity_use_dataset_bytes_not_host_path(monkeypatch):
    monkeypatch.setenv("RALPH_CODE_REVISION", "abc123")
    execution = {
        "identity_hash": "execution-hash",
        "cost": {"version": "round-trip-cost/v2"},
        "fill": {"version": "explicit-baseline-fill/v2"},
    }
    timestamp = datetime(2026, 9, 14, tzinfo=timezone.utc)
    db_a = _DB()
    db_b = _DB()
    common = {"dataset_hash": "same-bytes", "start": "2026-01-01T00:00:00Z"}
    worker.insert_economic_evaluation(
        db_a, "00000000-0000-0000-0000-000000000001", "tradeify", 50000,
        _supported_result(), timestamp, execution, {**common, "path": "/host-a/data"},
    )
    worker.insert_economic_evaluation(
        db_b, "00000000-0000-0000-0000-000000000001", "tradeify", 50000,
        _supported_result(), timestamp, execution, {**common, "path": "/host-b/data"},
    )
    assert db_a.calls[1][1]["source_snapshot_hash"] == db_b.calls[1][1]["source_snapshot_hash"]
    assert db_a.calls[1][1]["evaluation_key"] == db_b.calls[1][1]["evaluation_key"]

    db_c = _DB()
    worker.insert_economic_evaluation(
        db_c, "00000000-0000-0000-0000-000000000001", "tradeify", 50000,
        _supported_result(), timestamp, execution,
        {"dataset_hash": "different-bytes", "start": common["start"]},
    )
    assert db_a.calls[1][1]["evaluation_key"] != db_c.calls[1][1]["evaluation_key"]


def test_error_rows_use_current_version_for_fail_closed_invalidation():
    assert worker.UNSCORED_SCORE_VERSION == worker.CURRENT_SCORE_VERSION


def test_apex_is_explicitly_available_for_inventory_backfill_only():
    assert worker.valid_firm_size_pairs(["apex"], [50000]) == [("apex", 50000)]
    # The unattended alternate-firm sweep remains unchanged; Apex must be
    # operator-selected by an exact inventory manifest row.
    assert "apex" not in worker.ALL_FIRM_CONFIGS
