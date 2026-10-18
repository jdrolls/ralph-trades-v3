"""Replay receipts for #1097 immutable execution-fidelity evidence bundles."""
from __future__ import annotations

import importlib.util
from datetime import datetime, timezone
from pathlib import Path

import pytest


def _evidence_module():
    path = Path(__file__).resolve().parents[2] / "scripts" / "execution_fidelity_evidence.py"
    spec = importlib.util.spec_from_file_location("execution_fidelity_evidence", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _audit_module():
    path = Path(__file__).resolve().parents[2] / "scripts" / "post_market_audit.py"
    spec = importlib.util.spec_from_file_location("post_market_audit_evidence_fixture", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fixture_kwargs(shell_text: str):
    return {
        "audit_date": "2026-07-18",
        "audit_run_ids": {
            "post_market_audit": "post-market-audit:2026-07-18:deadbeef",
            "winner_run_id": "run-1097-fixture",
        },
        "category": "F_BUG_EXTRA_TRADES",
        "strategy": {
            "seat_id": 85,
            "winner_id": "winner-85",
            "instrument_id": "ES.v.0",
            "session": "start=09:30:00;end=16:00:00;days=1,2,3,4,5;timeframe=1m",
            "account_id": "7",
            "effective_account": "SimRalph-7",
            "strategy_type_id": "trend_mtf",
            "contract_size": 1.0,
            "slippage_tier": "standard",
            "sl_ticks": 20,
        },
        "counterfactual": {
            "status": "available",
            "backtest_signal_entries": [
                {"time": datetime(2026, 7, 18, 13, 30, tzinfo=timezone.utc), "action": "Buy"},
            ],
        },
        "live_timeline": {
            "live_signals_and_gates": {"signal_bar_dedup_skip": 1, "raw_log": shell_text},
            "orders": [{"status": "Filled", "created_at": "2026-07-18T13:30:04+00:00"}],
            "positions": [{"opened_at": "2026-07-18T13:30:05+00:00", "quantity": 1}],
            "nt_fills_and_reconciliation": {"kind": "matched_order"},
        },
        "referenced_rows": {
            "live_strategy": {"id": 85},
            "live_orders": [{"id": 501, "status": "Filled"}],
            "live_positions": [{"id": 601}],
            "nt_reconciliation": {"id": 701, "classification": "matched_order"},
        },
        "source_versions": {
            "executor_git_sha": "deadbeefcafebabe",
            "module_blob_shas": {
                "engine/src/live/executor.py": "a" * 40,
                "scripts/post_market_audit.py": "b" * 40,
                "scripts/archetype_verify.py": "c" * 40,
            },
            "semantic_components": {
                "executor_order_translation": "cross_trade_executor/v4.1",
                "strategy_signal_adapter": "strategy_signal_adapter/v1",
            },
            "fingerprint_schema_version": "execution-fingerprint/v1",
        },
        "expected_vs_observed": {
            "expected": "one live entry for one counterfactual signal",
            "observed": f"four extra live entries; executor log preserved literally: {shell_text}",
        },
        "confidence": "high",
        "evidence_gap_flags": ["linked_issue_numbers_unavailable", "repair_attempts_unavailable"],
        "history": {
            "prior_occurrences": [],
            "linked_issue_numbers": [],
            "repair_attempts": [],
            "deploy_versions": ["deadbeefcafebabe"],
        },
    }


def test_category_f_replay_has_stable_hash_pinned_source_and_inert_shell_text(tmp_path):
    evidence = _evidence_module()
    sentinel = tmp_path / "must-not-execute"
    shell_text = "$(touch /tmp/1097-evidence-shell-payload-never-executed) `uname -a`"

    bundle = evidence.build_bundle(**_fixture_kwargs(shell_text))
    first_hash = evidence.content_hash(bundle)
    second_hash = evidence.content_hash(evidence.build_bundle(**_fixture_kwargs(shell_text)))

    assert first_hash == second_hash == "sha256:650f804bbadda34d598c587b96d91659eeb9b25842ff7b8e5ee5d589f31d3044"
    assert bundle["source_versions"]["executor_git_sha"] == "deadbeefcafebabe"
    assert bundle["counterfactual"]["backtest_signal_entries"][0]["action"] == "Buy"
    assert bundle["live_timeline"]["orders"][0]["status"] == "Filled"
    assert bundle["live_timeline"]["live_signals_and_gates"]["raw_log"] == shell_text
    inert_text = f"$(touch {sentinel}) `uname -a`"
    inert_bundle = evidence.build_bundle(**_fixture_kwargs(inert_text))
    assert inert_bundle["live_timeline"]["live_signals_and_gates"]["raw_log"] == inert_text
    assert not sentinel.exists(), "shell-shaped audit data must never be evaluated"


def test_payload_missing_required_evidence_fails_loud():
    evidence = _evidence_module()
    bundle = evidence.build_bundle(**_fixture_kwargs("$(never-runs)"))
    del bundle["referenced_rows"]

    with pytest.raises(ValueError, match="missing required keys"):
        evidence._validate_bundle(bundle)


def test_existing_category_f_path_emits_one_bundle(monkeypatch):
    audit = _audit_module()
    captured = []

    class FakeTransaction:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class FakeSession:
        def begin(self):
            return FakeTransaction()

        def close(self):
            pass

    source_versions = _fixture_kwargs("literal")["source_versions"]
    monkeypatch.setattr(audit, "SyncSessionLocal", lambda: FakeSession())
    monkeypatch.setattr(audit.fidelity_evidence, "pinned_source_versions", lambda _root: source_versions)
    monkeypatch.setattr(audit.fidelity_evidence, "prior_occurrences", lambda *_args: [])
    monkeypatch.setattr(
        audit.fidelity_evidence,
        "persist_bundle",
        lambda _db, bundle: (captured.append(bundle) or (audit.fidelity_evidence.content_hash(bundle), True)),
    )
    strategy = (
        85, "trend_mtf", "ES.v.0", '{"sl_ticks":20,"base_timeframe":"1m"}', "SimRalph-7",
        1.0, None, None, "09:30:00", "16:00:00", "1,2,3,4,5", "live", 1,
        "winner-85", "run-1097-fixture", 7,
    )
    receipts = audit.emit_execution_fidelity_evidence_bundles(
        target_date=datetime(2026, 7, 18).date(),
        categories={"F_BUG_EXTRA_TRADES": [{
            "id": 85, "type": "trend_mtf", "instr": "ES.v.0", "account": "SimRalph-7",
            "bt_entries": [{"time": "2026-07-18T13:30:00+00:00", "action": "Buy"}],
            "live_trades": [], "explanation": "fixture Category-F extra live trade",
        }]},
        nt_findings=[], strats=[strategy], positions=[], orders=[],
        log_info={"signal_bar_dedup_skip": 1, "ct_fill_assumed": 0},
        copy_trade_records=[], crosstrade_rejections={},
    )

    assert len(receipts) == len(captured) == 1
    assert captured[0]["category"] == "F_BUG_EXTRA_TRADES"
    assert captured[0]["execution_fingerprint"].startswith("sha256:")
    assert captured[0]["source_versions"]["executor_git_sha"] == "deadbeefcafebabe"


def test_malformed_candidate_is_skipped_while_good_candidate_is_persisted(monkeypatch, capsys):
    audit = _audit_module()
    captured = []

    class FakeTransaction:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class FakeSession:
        def begin(self):
            return FakeTransaction()

        def close(self):
            pass

    source_versions = _fixture_kwargs("literal")["source_versions"]
    monkeypatch.setattr(audit, "SyncSessionLocal", lambda: FakeSession())
    monkeypatch.setattr(audit.fidelity_evidence, "pinned_source_versions", lambda _root: source_versions)
    monkeypatch.setattr(audit.fidelity_evidence, "prior_occurrences", lambda *_args: [])
    monkeypatch.setattr(
        audit.fidelity_evidence,
        "persist_bundle",
        lambda _db, bundle: (captured.append(bundle) or (audit.fidelity_evidence.content_hash(bundle), True)),
    )
    strategy = (
        85, "trend_mtf", "ES.v.0", '{"sl_ticks":20,"base_timeframe":"1m"}', "SimRalph-7",
        1.0, None, None, "09:30:00", "16:00:00", "1,2,3,4,5", "live", 1,
        "winner-85", "run-1097-fixture", 7,
    )
    candidate = {
        "type": "trend_mtf", "instr": "ES.v.0", "account": "SimRalph-7",
        "bt_entries": [{"time": "2026-07-18T13:30:00+00:00", "action": "Buy"}],
        "live_trades": [], "explanation": "fixture Category-F extra live trade",
    }

    receipts = audit.emit_execution_fidelity_evidence_bundles(
        target_date=datetime(2026, 7, 18).date(),
        categories={"F_BUG_EXTRA_TRADES": [
            {**candidate, "id": 999},
            {**candidate, "id": 85},
        ]},
        nt_findings=[], strats=[strategy], positions=[], orders=[],
        log_info={"signal_bar_dedup_skip": 1},
        copy_trade_records=[], crosstrade_rejections={},
    )

    assert len(receipts) == len(captured) == 1
    assert captured[0]["identity"]["seat_id"] == "85"
    assert "EXECUTION_FIDELITY_EVIDENCE_SKIPPED=1" in capsys.readouterr().out


def test_source_receipt_records_scoped_overrides_only_when_present(monkeypatch, tmp_path):
    """#2182: receipts without overrides keep their pre-#2182 shape byte for byte."""
    evidence = _evidence_module()
    monkeypatch.setenv("RALPH_EXECUTOR_GIT_SHA", "a" * 40)
    monkeypatch.setattr(evidence, "_git_value", lambda _root, expr: "blob:" + expr)
    monkeypatch.setattr(evidence._catalog, "SCOPED_COMPONENT_OVERRIDES", {})
    plain = evidence.pinned_source_versions(tmp_path)
    assert set(plain) == {"executor_git_sha", "module_blob_shas", "semantic_components", "fingerprint_schema_version"}

    scoped = {"instrument_contract_mapping_roll": {"root:GC": "instrument_roll_mapping/v2+gc-oct"}}
    monkeypatch.setattr(evidence._catalog, "SCOPED_COMPONENT_OVERRIDES", scoped)
    receipt = evidence.pinned_source_versions(tmp_path)
    assert receipt["semantic_scoped_overrides"] == scoped
    assert {k: v for k, v in receipt.items() if k != "semantic_scoped_overrides"} == plain
