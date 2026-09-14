"""Focused, database-free tests for scripts/inventory_cutover.py (#1899)."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).with_name("inventory_cutover.py")
SPEC = importlib.util.spec_from_file_location("inventory_cutover", SCRIPT)
assert SPEC and SPEC.loader
inventory = importlib.util.module_from_spec(SPEC)
sys.modules["inventory_cutover"] = inventory
SPEC.loader.exec_module(inventory)


def row(winner_id: str, *, active: bool = False, edge: str | None = None, archived: bool = False, **extra):
    value = {
        "winner_id": winner_id,
        "firm": "apex",
        "account_size": 50_000,
        "active_assignment": active,
        "edge_status": edge,
        "archived": archived,
        "strategy_identity": {"instrument": "NQ", "session": "us"},
        "assignment_identity": ({
            "sim_account_id": f"sim-{winner_id}", "prop_account_id": f"prop-{winner_id}",
            "prop_winner_id": winner_id, "live_strategy_id": f"live-{winner_id}",
            "strategy_type_id": "trend", "assigned_contract_size": 1,
            "session_start": "09:30:00", "session_end": "16:00:00",
            "trading_days": ["Mon", "Tue", "Wed", "Thu", "Fri"],
            "is_enabled": True, "sim_account_active": True,
        } if active else {}),
        "artifact_available": True,
    }
    value.update(extra)
    return value


class InventoryCutoverTests(unittest.TestCase):
    def test_optimizer_digest_closes_nested_hash_before_string_agg_separator(self):
        # Regression for the production cutover gate: PostgreSQL must receive
        # the separator as string_agg's second argument, not as an argument to
        # the nested md5 call.
        self.assertIn(
            "md5(COALESCE(encode(os.model_pickle, 'hex'), '')))), '' ORDER BY os.id",
            inventory.OPTIMIZER_SNAPSHOT_SQL,
        )

    def test_priority_order_is_active_then_edge_then_nonarchived_then_archived(self):
        candidates = inventory.normalize_rows([
            row("archive", archived=True), row("ordinary"), row("short", edge="edge_validated"),
            row("active", active=True),
        ], "cash-v2")
        self.assertEqual([candidate.winner_id for candidate in candidates],
                         ["active", "short", "ordinary", "archive"])
        self.assertEqual([candidate.priority for candidate in candidates], [0, 1, 2, 3])

    def test_duplicate_views_keep_active_assignment_identity(self):
        candidates = inventory.normalize_rows([
            row(
                "w1", active=True, edge="edge_validated",
                assignment_identity={"sim_account_id": "money-seat-7"},
            ),
            row("w1", active=True, assignment_identity={"sim_account_id": "money-seat-7"}),
        ], "cash-v2")
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].cohort, "active_assignment")
        self.assertEqual(candidates[0].assignment_identity["sim_account_id"], "money-seat-7")

    def test_secret_shaped_identity_keys_are_not_exported(self):
        manifest = inventory.build_manifest({"rows": [row(
            "w1", active=True,
            assignment_identity={"sim_account_id": "sim-1", "api_token": "do-not-export"},
        )]}, "cash-v2", generated_at="2026-09-14T00:00:00Z")
        encoded = json.dumps(manifest)
        self.assertNotIn("do-not-export", encoded)
        self.assertNotIn("api_token", encoded)

    def test_target_epoch_score_is_complete_and_other_epoch_is_pending(self):
        manifest = inventory.build_manifest({"rows": [
            row(
                "same", active=True, score_epoch="cash-v2",
                economic_evaluation_key="eval-1", source_snapshot_hash="snap-hash",
                source_revision="deadbeef",
            ),
            row("old", active=True, score_epoch="legacy-v1"),
        ]}, "cash-v2", generated_at="2026-09-14T00:00:00Z")
        summary = inventory.coverage_summary(manifest)
        self.assertEqual(summary["counts"], {"complete": 1, "pending": 1, "deferred": 0, "error": 0})
        self.assertFalse(summary["priority_complete"])
        self.assertFalse(summary["priority_resolved"])

    def test_self_asserted_complete_without_target_epoch_evidence_is_error(self):
        manifest = inventory.build_manifest({"rows": [row(
            "claimed", active=True, coverage_status="complete", coverage_reason="worker said so",
        )]}, "cash-v2")
        key = manifest["candidates"][0]["key"]
        self.assertEqual(manifest["coverage"][key]["status"], "error")
        with self.assertRaisesRegex(inventory.InventoryError, "priority coverage"):
            inventory.verify_activation(manifest)

    def test_worker_plan_pins_exact_target_epoch(self):
        candidate = inventory.normalize_rows([row("w1")], "firm-score-corrected-economics-v1")[0]
        self.assertIn("--target-epoch", candidate.worker_args)
        self.assertEqual(
            candidate.worker_args[candidate.worker_args.index("--target-epoch") + 1],
            "firm-score-corrected-economics-v1",
        )
        self.assertEqual(
            candidate.worker_args[candidate.worker_args.index("--winner-id") + 1], "w1"
        )
        self.assertIn("--include-honest-floor-failures", candidate.worker_args)

        archived = inventory.normalize_rows([row("old", archived=True)], "cash-v2")[0]
        self.assertIn("--include-archived", archived.worker_args)

    def test_execution_certificate_identity_is_preserved(self):
        candidate = inventory.normalize_rows([
            row("w1", execution_identity={
                "certificate_key": "cert-1", "fingerprint": "abc", "status": "valid",
            })
        ], "cash-v2")[0]
        self.assertEqual(candidate.execution_identity["certificate_key"], "cert-1")

    def test_flat_db_capture_fields_form_complete_strategy_and_run_identity(self):
        candidate = inventory.normalize_rows([row(
            "w1", active=True, strategy_identity=None, execution_identity=None,
            strategy_type_id="trend", instrument_id="NQ",
            strategy_parameters={"fast": 9}, parameters_hash="params-hash",
            winner_mode="pa", source_run_id="run-1",
            source_contract_policy="strict", fill_model_version="fill-v3",
            calendar_version="calendar-v1", rule_version="rules-v1",
            metric_version="metrics-v1",
        )], "cash-v2")[0]
        self.assertEqual(candidate.strategy_identity["instrument_id"], "NQ")
        self.assertEqual(candidate.strategy_identity["parameters"], {"fast": 9})
        self.assertEqual(candidate.evidence_identity["source_run_id"], "run-1")
        self.assertEqual(candidate.execution_identity["fill_model_version"], "fill-v3")

    def test_checkpoint_resumes_without_mutating_manifest(self):
        manifest = inventory.build_manifest({"rows": [row("active", active=True)]}, "cash-v2",
                                            generated_at="2026-09-14T00:00:00Z")
        original_hash = manifest["manifest_hash"]
        key = manifest["candidates"][0]["key"]
        checkpoint = inventory.checkpoint_for(manifest, {
            key: {"status": "complete", "reason": "worker-ok", "evidence": {
                "score_epoch": "cash-v2",
                "economic_evaluation_key": "eval-1",
                "source_snapshot_hash": "snap-hash",
                "source_revision": "deadbeef",
            }},
        })
        self.assertEqual(inventory.verify_activation(manifest, checkpoint)["priority_complete"], True)
        self.assertEqual(manifest["manifest_hash"], original_hash)

    def test_activation_accepts_explicitly_deferred_unsupported_priority_work(self):
        manifest = inventory.build_manifest({"rows": [row("active", active=True)]}, "cash-v2",
                                            generated_at="2026-09-14T00:00:00Z")
        key = manifest["candidates"][0]["key"]
        checkpoint = inventory.checkpoint_for(manifest, {
            key: {"status": "deferred", "reason": "missing bars"},
        })
        summary = inventory.verify_activation(manifest, checkpoint)
        self.assertFalse(summary["priority_complete"])
        self.assertTrue(summary["priority_resolved"])

    def test_activation_rejects_pending_priority_work(self):
        manifest = inventory.build_manifest({"rows": [row("active", active=True)]}, "cash-v2")
        with self.assertRaisesRegex(inventory.InventoryError, "priority coverage"):
            inventory.verify_activation(manifest)

    def test_manifest_tamper_is_rejected(self):
        manifest = inventory.build_manifest({"rows": [row("active", active=True)]}, "cash-v2",
                                            generated_at="2026-09-14T00:00:00Z")
        manifest["candidates"][0]["winner_id"] = "tampered"
        with self.assertRaisesRegex(inventory.InventoryError, "hash mismatch"):
            inventory.verify_activation(manifest)

    def test_distinct_active_accounts_are_not_collapsed(self):
        candidates = inventory.normalize_rows([
            row("w1", active=True, assignment_identity={"sim_account_id": "seat-a"}),
            row("w1", active=True, assignment_identity={"sim_account_id": "seat-b"}),
        ], "cash-v2")
        self.assertEqual(len(candidates), 2)
        self.assertNotEqual(candidates[0].key, candidates[1].key)

    def test_active_assignment_without_identity_is_preserved_and_deferred(self):
        manifest = inventory.build_manifest({"rows": [row(
            "w1", active=True, assignment_identity={}, prop_account_id=None,
            prop_winner_id=None, live_strategy_id=None, strategy_type_id=None,
            assigned_contract_size=None, session_start=None, session_end=None,
            trading_days=None, is_enabled=None, sim_account_active=None,
        )]}, "cash-v2")
        self.assertEqual(len(manifest["candidates"]), 1)
        self.assertEqual(manifest["coverage"][manifest["candidates"][0]["key"]]["status"], "deferred")

    def test_custom_trading_days_are_deferred_fail_closed(self):
        manifest = inventory.build_manifest({"rows": [row(
            "w1", active=True,
            assignment_identity={**row("w1", active=True)["assignment_identity"],
                                 "trading_days": ["Tue", "Wed"]},
        )]}, "cash-v2")
        key = manifest["candidates"][0]["key"]
        self.assertEqual(manifest["coverage"][key]["status"], "deferred")
        self.assertIn("trading_days", manifest["coverage"][key]["reason"])

    def test_complete_checkpoint_requires_immutable_evidence_identity(self):
        manifest = inventory.build_manifest({"rows": [row("active", active=True)]}, "cash-v2")
        key = manifest["candidates"][0]["key"]
        with self.assertRaisesRegex(inventory.InventoryError, "immutable economic evidence"):
            inventory.checkpoint_for(manifest, {key: {"status": "complete"}})

    def test_complete_checkpoint_requires_exact_target_epoch(self):
        manifest = inventory.build_manifest({"rows": [row("active", active=True)]}, "cash-v2")
        key = manifest["candidates"][0]["key"]
        with self.assertRaisesRegex(inventory.InventoryError, "target-epoch"):
            inventory.checkpoint_for(manifest, {key: {"status": "complete", "evidence": {
                "score_epoch": "cash-v1", "economic_evaluation_key": "eval-1",
                "source_snapshot_hash": "snap-hash", "source_revision": "deadbeef",
            }}})

    def test_cli_plan_is_dry_run_by_default(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            input_path = root / "snapshot.json"
            output_path = root / "manifest.json"
            input_path.write_text(json.dumps({"rows": [row("w1")] }), encoding="utf-8")
            self.assertEqual(inventory.main([
                "plan", "--input", str(input_path), "--target-epoch", "cash-v2",
                "--output", str(output_path),
            ]), 0)
            self.assertFalse(output_path.exists())

    def test_attribution_report_keeps_same_window_pair_and_fresh_window_denominator(self):
        manifest = inventory.build_manifest({"rows": [row("w1"), row("w2", edge="edge_validated")]}, "cash-v2")
        keys = [item["key"] for item in manifest["candidates"]]
        old = [{"candidate_key": key, "target_epoch": "legacy-v1", "window": "2026-01", "metrics": {"score": 1}}
               for key in keys]
        new = [{"candidate_key": keys[0], "target_epoch": "cash-v2", "window": "2026-01",
                "metrics": {"score": 3}},
               {"candidate_key": keys[1], "target_epoch": "cash-v2", "window": "2026-02",
                "metrics": {"score": 2}}]
        fresh = [{"candidate_key": keys[0], "target_epoch": "cash-v2", "window": "2026-03",
                  "metrics": {"score": 4}}]
        report = inventory.build_attribution_report(manifest, old, new, fresh)
        self.assertEqual(report["denominator"], 2)
        self.assertEqual(report["paired_same_window"], 1)
        self.assertEqual(report["fresh_window_paired"], 1)
        self.assertEqual(report["rows"][0]["attribution"], {"score": 2.0})
        self.assertEqual(report["by_cohort"]["nonarchived"]["denominator"], 1)

    def test_capture_is_repeatable_read_mode_filtered_and_does_not_expand_raw_rows(self):
        self.assertIn("w.edge_status = 'edge_validated'", inventory.PRIORITIZED_WINNERS_SQL)
        self.assertIn("fs.account_size", inventory.PRIORITIZED_WINNERS_SQL)
        self.assertIn("r.optimization_mode = w.winner_mode", inventory.PRIORITIZED_WINNERS_SQL)
        class Result:
            def __init__(self, rows):
                self.rows = rows
            def mappings(self):
                return self
            def all(self):
                return self.rows

        class DB:
            def __init__(self):
                self.calls = []
            def execute(self, statement, params):
                sql = str(statement)
                self.calls.append((sql, dict(params)))
                if "txid_current_snapshot" in sql:
                    return Result([{"snapshot_id": "1:2:"}])
                if "FROM prop_farm_accounts" in sql:
                    return Result([{"prop_account_id": "9", "winner_id": None, "firm": "apex",
                                     "account_size": 50000, "active_assignment": True}])
                if "FROM winners w" in sql and "COUNT(*)" not in sql:
                    return Result([{"winner_id": "w1", "status": "discovered"}])
                if "FROM runs" in sql and "GROUP BY r.code_revision" in sql:
                    return Result([{"code_revision": "rev", "dataset_hash": "data",
                                     "objective_identity": "obj", "row_count": 5}])
                if "FROM runs" in sql:
                    return Result([{"row_count": 201000 if "IS NULL" in sql else 5,
                                     "digest": "run-digest-" + str(params.get("mode", "unknown"))}])
                if "FROM bandit_weights" in sql or "FROM optimizer_state" in sql:
                    return Result([{"row_count": 1, "digest": "learning-" + str(params["mode"])}])
                if "FROM winner_firm_scores" in sql:
                    return Result([{"row_count": 2, "digest": "score-digest"}])
                if "GROUP BY CASE WHEN w.status" in sql:
                    return Result([
                        {"cohort": "archived", "row_count": 1, "digest": "archived-digest"},
                        {"cohort": "nonarchived", "row_count": 2, "digest": "active-digest"},
                    ])
                if "FROM winners" in sql:
                    return Result([{"row_count": 3, "digest": "winner-digest"}])
                return Result([])

        db = DB()
        capture = inventory.capture_database(db, "cash-v2")
        self.assertEqual(capture["transaction"]["isolation"], "repeatable_read")
        self.assertEqual(capture["populations"]["active_assignments"]["row_count"], 1)
        seat = capture["populations"]["active_assignments"]["rows"][0]
        seat_manifest = inventory.build_manifest({"rows": [seat]}, "cash-v2")
        seat_key = seat_manifest["candidates"][0]["key"]
        self.assertEqual(seat_manifest["coverage"][seat_key]["status"], "deferred")
        self.assertEqual(capture["populations"]["raw_trials"]["row_count"], 201010)
        unknown_calls = [(sql, params) for sql, params in db.calls
                         if "FROM runs" in sql and "IS NULL" in sql]
        self.assertEqual(len(unknown_calls), 1)
        self.assertIn("NOT IN ('eval', 'pa')", unknown_calls[0][0])
        self.assertEqual(set(capture["populations"]["winner_cohorts"]), {"archived", "nonarchived"})
        self.assertNotIn("rows", capture["populations"]["raw_trials"])
        self.assertEqual(capture["source_hashes"]["source_revision"], inventory._resolve_source_revision())
        self.assertEqual(capture["source_hashes"]["source_snapshot_id"], "1:2:")
        self.assertRegex(capture["source_hashes"]["source_snapshot_hash"], r"^[0-9a-f]{64}$")
        repeated = inventory.capture_database(db, "cash-v2", source_revision="deployed-revision-1")
        self.assertEqual(repeated["source_hashes"]["source_snapshot_hash"],
                         capture["source_hashes"]["source_snapshot_hash"])
        self.assertEqual(
            inventory.build_manifest(capture, "cash-v2")["source_hashes"],
            capture["source_hashes"],
        )
        run_calls = [(sql, params) for sql, params in db.calls
                     if "FROM runs" in sql and "optimization_mode = :mode" in sql]
        self.assertEqual({params["mode"] for _, params in run_calls}, {"eval", "pa"})
        self.assertTrue(all("optimization_mode =" in sql for sql, _ in run_calls))

    def test_capture_manifest_prepare_activate_round_trip_uses_canonical_identity(self):
        class Result:
            def __init__(self, rows): self.rows = rows
            def mappings(self): return self
            def all(self): return self.rows

        class CaptureDB:
            def execute(self, statement, params):
                sql = str(statement)
                if "txid_current_snapshot" in sql:
                    return Result([{"snapshot_id": "10:20:"}])
                if "FROM prop_farm_accounts" in sql:
                    return Result([{
                        "prop_account_id": "seat-1", "winner_id": "w1", "firm": "apex",
                        "account_size": 50000, "active_assignment": True,
                    }])
                if "FROM winners w" in sql and "COUNT(*)" not in sql:
                    return Result([{"winner_id": "w1", "status": "discovered"}])
                if "FROM runs" in sql and "GROUP BY r.code_revision" in sql:
                    return Result([])
                if "FROM runs" in sql:
                    return Result([{"row_count": 0, "digest": "empty"}])
                if "FROM bandit_weights" in sql or "FROM optimizer_state" in sql:
                    return Result([])
                if "FROM winner_firm_scores" in sql:
                    return Result([{"row_count": 0, "digest": "empty"}])
                if "GROUP BY CASE WHEN w.status" in sql:
                    return Result([])
                if "FROM winners" in sql:
                    return Result([{"row_count": 0, "digest": "empty"}])
                return Result([])

        capture = inventory.capture_database(
            CaptureDB(), "cash-v2", source_revision="deployed-revision-1"
        )
        manifest = inventory.build_manifest(capture, "cash-v2", generated_at="2026-09-14T00:00:00Z")
        self.assertEqual(len(manifest["candidates"]), 2)
        self.assertEqual({candidate["priority"] for candidate in manifest["candidates"]}, {0, 1})
        self.assertEqual(
            inventory._manifest_source_identity(manifest),
            {
                "source_revision": "deployed-revision-1",
                "source_snapshot_id": "10:20:",
                "source_snapshot_hash": capture["source_hashes"]["source_snapshot_hash"],
            },
        )
        updates = {
            candidate["key"]: {"status": "deferred", "reason": "operator review required"}
            for candidate in manifest["candidates"]
        }
        checkpoint = inventory.checkpoint_for(manifest, updates)

        class ActivationDB:
            def execute(self, statement, params):
                sql = str(statement)
                identity = capture["source_hashes"]
                if "ralph_activate_economic_model_epoch" in sql:
                    return Result([{"epoch_id": 77}])
                if "WHERE epoch_key" in sql:
                    return Result([{
                        "id": 77, "epoch_key": "cash-v2", "objective_identity": "obj",
                        **inventory.CORRECTED_EPOCH_IDENTITY,
                        **{key: identity[key] for key in (
                            "source_revision", "source_snapshot_id", "source_snapshot_hash"
                        )}, "state": "prepared",
                    }])
                return Result([{
                    "id": 77, "epoch_key": "cash-v2", "state": "activated",
                    **{key: identity[key] for key in (
                        "source_revision", "source_snapshot_id", "source_snapshot_hash"
                    )},
                }])

        receipt = inventory.activate_database(
            ActivationDB(), manifest, checkpoint, epoch_key="cash-v2"
        )
        self.assertEqual(receipt["db_activation"]["state"], "activated")
        self.assertEqual(receipt["db_activation"]["source_snapshot_hash"],
                         capture["source_hashes"]["source_snapshot_hash"])

    def test_optional_db_activation_matches_prepared_epoch_and_records_state(self):
        manifest = inventory.build_manifest({"source_hashes": {
            "source_revision": "rev-1", "source_snapshot_id": "snap-1",
            "source_snapshot_hash": "hash-1",
        }, "rows": [row("w1")]}, "cash-v2")

        class Result:
            def __init__(self, rows): self.rows = rows
            def mappings(self): return self
            def all(self): return self.rows

        class DB:
            def execute(self, statement, params):
                sql = str(statement)
                if "ralph_activate_economic_model_epoch" in sql:
                    return Result([{"epoch_id": 11}])
                if "WHERE epoch_key" in sql:
                    return Result([{"id": 11, "epoch_key": "cash-v2",
                                     **inventory.CORRECTED_EPOCH_IDENTITY,
                                     "source_revision": "rev-1", "source_snapshot_id": "snap-1",
                                     "source_snapshot_hash": "hash-1", "state": "prepared"}])
                return Result([{"id": 11, "epoch_key": "cash-v2", "state": "activated",
                                 "source_revision": "rev-1", "source_snapshot_id": "snap-1",
                                 "source_snapshot_hash": "hash-1"}])

        receipt = inventory.activate_database(DB(), manifest, None, epoch_key="cash-v2")
        self.assertEqual(receipt["db_activation"]["epoch_id"], 11)
        self.assertEqual(receipt["db_activation"]["state"], "activated")

    def test_db_reconciliation_populates_complete_evidence_for_each_matching_seat(self):
        rows = [row("w1", active=True, assignment_identity={
            **row("w1", active=True)["assignment_identity"], "sim_account_id": seat,
            "prop_account_id": f"prop-{seat}", "live_strategy_id": f"live-{seat}",
        }) for seat in ("seat-a", "seat-b")]
        manifest = inventory.build_manifest({"source_hashes": {
            "source_revision": "rev-1", "source_snapshot_id": "snap-1",
            "source_snapshot_hash": "hash-1",
        }, "rows": rows}, "cash-v2")

        class Result:
            def __init__(self, rows): self.rows = rows
            def mappings(self): return self
            def all(self): return self.rows

        class DB:
            def execute(self, statement, params):
                sql = str(statement)
                if "economic_model_epoch_current_state" in sql:
                    return Result([{
                        "id": 9, "epoch_key": "cash-v2", "state": "prepared",
                        **inventory.CORRECTED_EPOCH_IDENTITY,
                        "source_revision": "rev-1", "source_snapshot_id": "snap-1",
                        "source_snapshot_hash": "hash-1",
                    }])
                return Result([{
                    "winner_id": "w1", "firm": "apex", "account_size": 50000,
                    "publication_status": "published", "error_message": None,
                    "economic_evaluation_key": "eval-1",
                    "source_snapshot_hash": "evidence-hash", "source_revision": "rev-1",
                }])

        checkpoint = inventory.reconcile_checkpoint(DB(), manifest)
        self.assertEqual(checkpoint["summary"]["priority_counts"]["complete"], 2)
        self.assertTrue(checkpoint["summary"]["priority_complete"])
        self.assertTrue(all(
            entry["evidence"]["score_epoch"] == "cash-v2"
            for entry in checkpoint["coverage"].values()
        ))


if __name__ == "__main__":
    unittest.main()
