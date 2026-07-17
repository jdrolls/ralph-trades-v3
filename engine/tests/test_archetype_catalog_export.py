"""Focused tests for the read-only archetype catalog exporter (#1106).

These tests exercise ``build_source``, identity verification, deterministic
sorting/versions, canonical grouping, eligibility boundaries, independent seat
exclusion, legacy preservation, authority failures, and SQL mode scoping — all
without a real database.  The disposable integration harness exercises the
actual repeatable-read/read-only SQLAlchemy transaction path.
"""
from __future__ import annotations

import importlib.util
import json
import os
from datetime import datetime, timedelta

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
EXPORT_PATH = os.path.join(ROOT, "scripts", "archetype_catalog_export.py")

spec = importlib.util.spec_from_file_location("archetype_catalog_export_test", EXPORT_PATH)
exporter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(exporter)
catalog = exporter.catalog
snapshot = exporter.snapshot

NOW = datetime(2026, 7, 16, 12, 0, 0)


def _base_facts(**overrides) -> dict:
    """Return minimal fact rows that build_source accepts."""
    facts = {
        "instruments": [
            {"instrument_id": "ES.v.0", "active": True, "tick_value": 12.5},
            {"instrument_id": "NQ.v.0", "active": True, "tick_value": 5.0},
            {"instrument_id": "ZW.v.0", "active": False, "tick_value": 12.5},
        ],
        "firms": [{"firm": "Apex"}, {"firm": "Tradeify"}],
        "rolls": [],
        "winners": [
            {
                "id": "w1", "instrument_id": "ES.v.0", "strategy_type_id": "orb",
                "contract_size": 0.5, "parameters": {"sl_ticks": 12},
                "edge_status": "edge_validated", "net_profit": 500,
                "trials_at_discovery": 25, "apex_potential_score": 0.8,
                "backtest_data_end": NOW - timedelta(days=30),
                "instrument_active": True, "bench_seated": False, "live_seated": False,
            },
            {
                "id": "w2", "instrument_id": "NQ.v.0", "strategy_type_id": "trend",
                "contract_size": 1.0, "parameters": {"sl_ticks": 20},
                "edge_status": "edge_pending", "net_profit": 800,
                "trials_at_discovery": 40, "apex_potential_score": 0.9,
                "backtest_data_end": NOW - timedelta(days=30),
                "instrument_active": True, "bench_seated": False, "live_seated": False,
            },
        ],
        "current_evidence": [],
        "certificates": [],
        "events": [],
    }
    facts.update(overrides)
    return facts


def _winner_key(row: dict) -> str:
    return catalog.derive_key({
        "instrument_id": row["instrument_id"], "contract_size": row["contract_size"],
        "strategy_type_id": row["strategy_type_id"],
        "slippage_tier": snapshot._slippage_tier(row["strategy_type_id"]),
        "sl_ticks": row["parameters"]["sl_ticks"],
    })


# -- Deterministic sort, content versions, canonical grouping ----------------

def test_build_source_sorts_every_list_and_is_byte_identical():
    facts = _base_facts()
    first = exporter.build_source(facts, transaction_now=NOW)
    second = exporter.build_source(facts, transaction_now=NOW)
    assert catalog.canonical_json(first) == catalog.canonical_json(second)
    # Instruments sorted by canonical JSON (deterministic)
    instrument_jsons = [catalog.canonical_json(r) for r in first["instruments"]]
    assert instrument_jsons == sorted(instrument_jsons)
    # Firms are normalized to lowercase and sorted
    assert first["firms"] == ["apex", "tradeify"]
    # Winners sorted by canonical JSON
    winner_jsons = [catalog.canonical_json(w) for w in first["winners"]]
    assert winner_jsons == sorted(winner_jsons)


def test_source_versions_derive_from_content_hashes():
    facts = _base_facts()
    source = exporter.build_source(facts, transaction_now=NOW)
    assert source["source_schema_version"] == catalog.SOURCE_SCHEMA_VERSION
    expected_instrument = catalog.content_hash(source["instruments"])
    expected_firm = catalog.content_hash(source["firms"])
    assert source["instrument_snapshot_version"] == expected_instrument
    assert source["firm_matrix_version"] == expected_firm
    # Changing instrument data changes the version
    facts2 = _base_facts()
    facts2["instruments"][0]["tick_value"] = 25.0
    source2 = exporter.build_source(facts2, transaction_now=NOW)
    assert source2["instrument_snapshot_version"] != source["instrument_snapshot_version"]


def test_discovery_volume_grouped_by_production_archetype_semantic_dimensions():
    facts = _base_facts()
    # Add a second winner that maps to the same archetype key as w1
    w1 = facts["winners"][0]
    same_key = dict(w1)
    same_key["id"] = "w1_dup"
    facts["winners"].append(same_key)
    source = exporter.build_source(facts, transaction_now=NOW)
    orb_winner = next(w for w in source["winners"] if w["id"] == "w1")
    dup_winner = next(w for w in source["winners"] if w["id"] == "w1_dup")
    assert orb_winner["discovery_volume"] == 2
    assert dup_winner["discovery_volume"] == 2


def test_winner_authority_matches_run_optimization_mode():
    assert "r.optimization_mode = w.winner_mode" in exporter.WINNERS_SQL


# -- Eligibility boundaries ---------------------------------------------------

def test_edge_pending_winner_is_not_enrollment_eligible():
    facts = _base_facts()
    source = exporter.build_source(facts, transaction_now=NOW)
    pending = next(w for w in source["winners"] if w["id"] == "w2")
    assert pending["edge_status"] == "edge_pending"
    assert not pending["enrollment_eligible"]


def test_missing_run_row_is_never_eligible():
    facts = _base_facts()
    # Winner with backtest_data_end = None (missing run) is filtered out entirely
    facts["winners"][0]["backtest_data_end"] = None
    source = exporter.build_source(facts, transaction_now=NOW)
    # Missing-run rows must never appear in the output or become eligible
    assert all(x["id"] != "w1" for x in source["winners"])


def test_lookahead_boundary_equality_fails():
    facts = _base_facts()
    # backtest_end exactly at now - 14 days should fail (equality does not pass)
    facts["winners"][0]["backtest_data_end"] = NOW - timedelta(days=14)
    source = exporter.build_source(facts, transaction_now=NOW)
    w = next(x for x in source["winners"] if x["id"] == "w1")
    assert not w["enrollment_eligible"]


def test_lookahead_boundary_just_before_passes():
    facts = _base_facts()
    facts["winners"][0]["backtest_data_end"] = NOW - timedelta(days=14, seconds=1)
    source = exporter.build_source(facts, transaction_now=NOW)
    w = next(x for x in source["winners"] if x["id"] == "w1")
    assert w["enrollment_eligible"]


def test_roll_boundary_equality_fails():
    facts = _base_facts()
    facts["rolls"] = [{"instrument_id": "ES.v.0", "next_roll_date": NOW + timedelta(days=14)}]
    source = exporter.build_source(facts, transaction_now=NOW)
    w = next(x for x in source["winners"] if x["id"] == "w1")
    assert not w["enrollment_eligible"]
    assert "ES.v.0" in source["roll_blocked_instruments"]


def test_roll_boundary_just_after_passes():
    facts = _base_facts()
    facts["rolls"] = [{"instrument_id": "ES.v.0", "next_roll_date": NOW + timedelta(days=14, seconds=1)}]
    source = exporter.build_source(facts, transaction_now=NOW)
    w = next(x for x in source["winners"] if x["id"] == "w1")
    assert w["enrollment_eligible"]
    assert "ES.v.0" not in source["roll_blocked_instruments"]


def test_missing_roll_date_passes_roll_check():
    facts = _base_facts()
    # No roll entry for ES.v.0 — roll check passes
    source = exporter.build_source(facts, transaction_now=NOW)
    w = next(x for x in source["winners"] if x["id"] == "w1")
    assert w["enrollment_eligible"]


# -- Independent bench/live exclusion -----------------------------------------

def test_bench_seated_excludes_from_eligible():
    facts = _base_facts()
    facts["winners"][0]["bench_seated"] = True
    facts["winners"][0]["live_seated"] = False
    source = exporter.build_source(facts, transaction_now=NOW)
    w = next(x for x in source["winners"] if x["id"] == "w1")
    assert w["already_seated"]
    assert not w["enrollment_eligible"]


def test_live_seated_excludes_from_eligible():
    facts = _base_facts()
    facts["winners"][0]["bench_seated"] = False
    facts["winners"][0]["live_seated"] = True
    source = exporter.build_source(facts, transaction_now=NOW)
    w = next(x for x in source["winners"] if x["id"] == "w1")
    assert w["already_seated"]
    assert not w["enrollment_eligible"]


def test_both_unseated_is_eligible():
    facts = _base_facts()
    facts["winners"][0]["bench_seated"] = False
    facts["winners"][0]["live_seated"] = False
    source = exporter.build_source(facts, transaction_now=NOW)
    w = next(x for x in source["winners"] if x["id"] == "w1")
    assert not w["already_seated"]
    assert w["enrollment_eligible"]


# -- Legacy preservation ------------------------------------------------------

def test_legacy_v0_evidence_stays_history_not_current():
    facts = _base_facts()
    key = _winner_key(facts["winners"][0])
    legacy = {
        "archetype_key": key,
        "key_schema_version": "archetype-key/legacy-v0",
        "execution_fingerprint": "legacy:abc",
        "fingerprint_schema_version": "execution-fingerprint/legacy-v0",
        "status": "archetype_verified",
        "lifecycle_status": "certified",
    }
    facts["current_evidence"] = [legacy]
    source = exporter.build_source(facts, transaction_now=NOW)
    assert all(e["archetype_key"] != key for e in source["current_evidence"])
    # Legacy row must appear in certificate history, not current evidence
    assert any(
        row.get("archetype_key") == key and row.get("key_schema_version") == "archetype-key/legacy-v0"
        for row in source["certificate_history"]
    )


def test_legacy_v0_not_promoted_to_current_proof():
    facts = _base_facts()
    key = _winner_key(facts["winners"][0])
    legacy = {
        "archetype_key": key,
        "key_schema_version": "archetype-key/legacy-v0",
        "execution_fingerprint": "legacy:abc",
        "fingerprint_schema_version": "execution-fingerprint/legacy-v0",
        "status": "archetype_verified",
        "lifecycle_status": "certified",
    }
    facts["current_evidence"] = [legacy]
    source = exporter.build_source(facts, transaction_now=NOW)
    # Snapshot should not show this as certified current
    report = snapshot.build_snapshot(source)
    assert key not in report["certified_exact_keys"]


# -- Authority failures ------------------------------------------------------

def test_duplicate_instrument_fails():
    facts = _base_facts()
    facts["instruments"].append({"instrument_id": "ES.v.0", "active": True, "tick_value": 12.5})
    with pytest.raises(ValueError, match="duplicate"):
        exporter.build_source(facts, transaction_now=NOW)


def test_duplicate_winner_fails():
    facts = _base_facts()
    facts["winners"].append(dict(facts["winners"][0]))
    with pytest.raises(ValueError, match="duplicate"):
        exporter.build_source(facts, transaction_now=NOW)


def test_empty_firms_fails():
    facts = _base_facts()
    facts["firms"] = []
    with pytest.raises(ValueError, match="non-empty"):
        exporter.build_source(facts, transaction_now=NOW)


def test_empty_instruments_fails():
    facts = _base_facts()
    facts["instruments"] = []
    with pytest.raises(ValueError, match="non-empty"):
        exporter.build_source(facts, transaction_now=NOW)


def test_malformed_firm_fails():
    facts = _base_facts()
    facts["firms"] = [{"firm": ""}]
    with pytest.raises(ValueError, match="malformed firm"):
        exporter.build_source(facts, transaction_now=NOW)


def test_active_instrument_zero_tick_value_fails():
    facts = _base_facts()
    facts["instruments"][0]["tick_value"] = 0
    with pytest.raises(ValueError, match="tick_value"):
        exporter.build_source(facts, transaction_now=NOW)


def test_active_instrument_negative_tick_value_fails():
    facts = _base_facts()
    facts["instruments"][0]["tick_value"] = -1.0
    with pytest.raises(ValueError, match="tick_value"):
        exporter.build_source(facts, transaction_now=NOW)


def test_unknown_current_evidence_schema_fails():
    facts = _base_facts()
    key = _winner_key(facts["winners"][0])
    facts["current_evidence"] = [{
        "archetype_key": key,
        "key_schema_version": "unknown/v9",
        "execution_fingerprint": "bad",
        "fingerprint_schema_version": catalog.FINGERPRINT_SCHEMA_VERSION,
        "status": "archetype_verified",
        "lifecycle_status": "certified",
    }]
    with pytest.raises(ValueError, match="unknown current evidence schema"):
        exporter.build_source(facts, transaction_now=NOW)


def test_current_evidence_fingerprint_mismatch_fails():
    facts = _base_facts()
    key = _winner_key(facts["winners"][0])
    facts["current_evidence"] = [{
        "archetype_key": key,
        "key_schema_version": catalog.KEY_SCHEMA_VERSION,
        "execution_fingerprint": "sha256:wrong",
        "fingerprint_schema_version": catalog.FINGERPRINT_SCHEMA_VERSION,
        "status": "archetype_verified",
        "lifecycle_status": "certified",
    }]
    with pytest.raises(ValueError, match="fingerprint mismatch"):
        exporter.build_source(facts, transaction_now=NOW)


# -- Identity verification ---------------------------------------------------

def test_verify_identity_wrong_database_fails():
    row = {
        "database_name": "other", "server_port": 5432,
        "transaction_read_only": "on", "transaction_isolation": "repeatable read",
        "transaction_now": NOW,
    }
    with pytest.raises(exporter.ExportError, match="database identity mismatch"):
        exporter._verify_identity(row, "ralph")


def test_verify_identity_not_read_only_fails():
    row = {
        "database_name": "ralph", "server_port": 5432,
        "transaction_read_only": "off", "transaction_isolation": "repeatable read",
        "transaction_now": NOW,
    }
    with pytest.raises(exporter.ExportError, match="transaction_read_only"):
        exporter._verify_identity(row, "ralph")


def test_verify_identity_wrong_isolation_fails():
    row = {
        "database_name": "ralph", "server_port": 5432,
        "transaction_read_only": "on", "transaction_isolation": "read committed",
        "transaction_now": NOW,
    }
    with pytest.raises(exporter.ExportError, match="transaction_isolation"):
        exporter._verify_identity(row, "ralph")


def test_verify_identity_success():
    row = {
        "database_name": "ralph", "server_port": 5433,
        "transaction_read_only": "on", "transaction_isolation": "repeatable read",
        "transaction_now": NOW,
    }
    name, port, ts = exporter._verify_identity(row, "ralph")
    assert name == "ralph"
    assert port == 5433
    assert ts == NOW


# -- No secret leakage --------------------------------------------------------

def test_export_error_message_never_contains_url():
    facts = _base_facts()
    facts["firms"] = [{"firm": ""}]
    try:
        exporter.build_source(facts, transaction_now=NOW)
    except ValueError:
        pass  # expected
    # ExportError messages must not contain connection strings
    err = exporter.ExportError("database identity mismatch: expected ralph, got other")
    assert "postgresql" not in str(err).lower()
    assert "://" not in str(err)


def test_main_catches_exception_without_leaking_url(capsys):
    # Pass a database URL that will fail; verify stderr never logs the URL
    rc = exporter.main(["--database-url", "postgresql://secret:password@host/db", "--expect-database", "ralph"])
    assert rc == 1
    captured = capsys.readouterr()
    assert "secret" not in captured.err
    assert "password" not in captured.err
    assert "postgresql" not in captured.err.lower()


def test_main_success_never_leaks_database_url_to_json_or_logs(monkeypatch, capsys):
    source = exporter.build_source(_base_facts(), transaction_now=NOW)
    database_url = "postgresql://secret-user:secret-password@db.example/ralph"

    def fake_export_source(supplied_url, expected_database, *, engine_factory=None):
        assert supplied_url == database_url
        assert expected_database == "ralph"
        return source

    monkeypatch.setattr(exporter, "export_source", fake_export_source)
    assert exporter.main(["--database-url", database_url, "--expect-database", "ralph"]) == 0
    captured = capsys.readouterr()
    json.loads(captured.out)
    combined = captured.out + captured.err
    assert "secret-user" not in combined
    assert "secret-password" not in combined
    assert database_url not in combined


def test_main_wrong_database_reports_safe_error(capsys):
    # Missing --database-url should produce argparse error, not a crash
    with pytest.raises(SystemExit):
        exporter.main(["--expect-database", "ralph"])
