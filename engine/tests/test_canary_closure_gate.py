"""Pinned two-green and fix:* label validation for #1097 closure."""
from __future__ import annotations

import importlib.util
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "canary_closure_gate.py"
SPEC = importlib.util.spec_from_file_location("canary_closure_gate_for_test", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)

FINGERPRINT = "sha256:" + "a" * 64
VERSION = "b" * 40
OTHER_VERSION = "c" * 40
POLICY_HASH = "sha256:" + "d" * 64


def green(session_date: str, *, version=VERSION, synthetic=False):
    return {
        "date": session_date,
        "issue": 1097,
        "closedAt": "2026-07-18T12:00:00Z",
        "signature": f"CANARY|fixed_path|{FINGERPRINT}",
        "action": "closure_green",
        "fingerprint": FINGERPRINT,
        "version": version,
        "detector_layer": "DB/fidelity",
        "evidence_kind": "real_canary",
        "synthetic": synthetic,
        "real_fill_count": 2,
    }


def evaluate(rows, labels):
    return gate.evaluate_closure_gate(
        rows=rows,
        issue_number=1097,
        fingerprint=FINGERPRINT,
        version=VERSION,
        detector_layer="DB/fidelity",
        labels=labels,
        upstream_approved=True,
    )


def test_blocks_with_fewer_than_two_distinct_green_sessions():
    result = evaluate([green("2026-07-16"), green("2026-07-16")], [{"name": "fix:live-execution"}])
    assert result["closeable"] is False
    assert result["green_sessions"] == ["2026-07-16"]
    assert "fewer_than_two_version_pinned_green_sessions" in result["reasons"]


def test_wrong_version_green_never_counts():
    result = evaluate(
        [green("2026-07-16"), green("2026-07-17", version=OTHER_VERSION)],
        [{"name": "fix:live-execution"}],
    )
    assert result["closeable"] is False
    assert result["green_sessions"] == ["2026-07-16"]
    assert "wrong_version_green_ignored" in result["reasons"]


def test_blocks_zero_or_multiple_fix_labels():
    rows = [green("2026-07-16"), green("2026-07-17")]
    no_label = evaluate(rows, [{"name": "execution-fidelity"}])
    assert no_label["closeable"] is False
    assert "missing_fix_label" in no_label["reasons"]

    multiple = evaluate(
        rows,
        [{"name": "fix:live-execution"}, {"name": "fix:infra"}],
    )
    assert multiple["closeable"] is False
    assert "multiple_fix_labels" in multiple["reasons"]


def test_ready_only_on_two_same_version_real_greens_and_one_fix_label():
    rows = [
        # Legacy/unpinned and synthetic evidence are both inert.
        {"date": "2026-07-15", "issue": 1097, "action": "closure_green"},
        green("2026-07-15", synthetic=True),
        green("2026-07-16"),
        green("2026-07-17"),
    ]
    result = evaluate(rows, [{"name": "fix:audit-classifier"}, {"name": "bug"}])
    assert result["closeable"] is True
    assert result["reasons"] == []
    assert result["green_sessions"] == ["2026-07-16", "2026-07-17"]
    assert result["fix_labels"] == ["fix:audit-classifier"]


def test_weekend_rows_do_not_count_as_trading_sessions():
    result = evaluate(
        [green("2026-07-17"), green("2026-07-18")],
        [{"name": "fix:infra"}],
    )
    assert result["closeable"] is False
    assert result["green_sessions"] == ["2026-07-17"]


def test_upstream_policy_slo_promotion_receipt_is_also_required():
    result = gate.evaluate_closure_gate(
        rows=[green("2026-07-16"), green("2026-07-17")],
        issue_number=1097,
        fingerprint=FINGERPRINT,
        version=VERSION,
        detector_layer="DB/fidelity",
        labels=[{"name": "fix:infra"}],
        upstream_approved=False,
    )
    assert result["closeable"] is False
    assert "upstream_policy_slo_promotion_not_proven" in result["reasons"]


def test_materializes_slo_green_sessions_into_existing_ledger_idempotently(tmp_path):
    promotion = {
        "event_hash": "sha256:" + "d" * 64,
        "feature_name": "fixed_path",
        "created_at": "2026-07-18T12:00:00Z",
        "evidence": {
            "slo_verdict": {
                "metrics": {
                    "green_sessions": [
                        {
                            "session_date": "2026-07-16",
                            "detector_layer": "DB/fidelity",
                            "matched_real_fills": 2,
                            "seat_ids": [11],
                            "evidence_kind": "real_canary",
                        },
                        {
                            "session_date": "2026-07-17",
                            "detector_layer": "DB/fidelity",
                            "matched_real_fills": 3,
                            "seat_ids": [11],
                            "evidence_kind": "real_canary",
                        },
                    ]
                }
            }
        },
    }
    ledger = tmp_path / "closure_watch.jsonl"
    assert gate.sync_rollout_green_sessions(
        ledger_path=ledger,
        issue_number=1097,
        fingerprint=FINGERPRINT,
        version=VERSION,
        detector_layer="DB/fidelity",
        promotion=promotion,
    ) == 2
    assert gate.sync_rollout_green_sessions(
        ledger_path=ledger,
        issue_number=1097,
        fingerprint=FINGERPRINT,
        version=VERSION,
        detector_layer="DB/fidelity",
        promotion=promotion,
    ) == 0
    rows, malformed = gate.read_ledger(ledger)
    assert malformed == 0
    assert len(rows) == 2


class QueryResult:
    def __init__(self, row):
        self.row = row

    def mappings(self):
        return self

    def one_or_none(self):
        return self.row


class ClosureContextDB:
    def __init__(self, *, latest_decision="approve", pinned_issue=1097):
        self.latest_decision = latest_decision
        self.pinned_issue = pinned_issue

    def execute(self, statement, params=None):
        sql = " ".join(str(statement).split())
        if "FROM lock_canary_rollout_config()" in sql:
            return QueryResult({"mode": "bounded"})
        if "FROM execution_fidelity_evidence_bundles" in sql:
            return QueryResult({"bundle_hash": "sha256:" + "e" * 64, "execution_fingerprint": FINGERPRINT})
        if "FROM canary_rollout_events" in sql:
            return QueryResult({
                "event_hash": "sha256:" + "f" * 64,
                "feature_name": "fixed_path",
                "target_commit": VERSION,
                "rollback_to_commit": OTHER_VERSION,
                "created_at": "2026-07-18T12:00:00Z",
                "evidence": {
                    "issue_number": self.pinned_issue,
                    "originating_bundle_hash": "sha256:" + "e" * 64,
                    "policy_decision": "approve",
                    "policy_decision_hash": POLICY_HASH,
                    "slo_verdict": {"result": "pass"},
                },
            })
        if "decision_hash = :decision_hash" in sql:
            return QueryResult({
                "decision_hash": POLICY_HASH,
                "decision": "approve",
                "reasons": [],
                "calibration_state": "calibrated",
            })
        if "FROM fidelity_policy_decisions" in sql:
            return QueryResult({
                "decision_hash": POLICY_HASH,
                "decision": self.latest_decision,
                "reasons": [] if self.latest_decision == "approve" else ["blocked"],
                "calibration_state": "calibrated",
            })
        raise AssertionError(sql)


def test_closure_context_rechecks_latest_policy_and_exact_issue_pin():
    bundle_hash = "sha256:" + "e" * 64
    approved = gate.load_closure_context(
        ClosureContextDB(),
        feature_name="fixed_path",
        bundle_hash=bundle_hash,
        version=VERSION,
        issue_number=1097,
    )
    assert approved["upstream_approved"] is True

    latest_block = gate.load_closure_context(
        ClosureContextDB(latest_decision="block"),
        feature_name="fixed_path",
        bundle_hash=bundle_hash,
        version=VERSION,
        issue_number=1097,
    )
    assert latest_block["upstream_approved"] is False

    wrong_issue = gate.load_closure_context(
        ClosureContextDB(pinned_issue=1098),
        feature_name="fixed_path",
        bundle_hash=bundle_hash,
        version=VERSION,
        issue_number=1097,
    )
    assert wrong_issue["upstream_approved"] is False
