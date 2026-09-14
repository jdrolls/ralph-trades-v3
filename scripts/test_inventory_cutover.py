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
        "assignment_identity": {"sim_account_id": f"sim-{winner_id}"} if active else {},
        "artifact_available": True,
    }
    value.update(extra)
    return value


class InventoryCutoverTests(unittest.TestCase):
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
        self.assertEqual(candidates[0].assignment_identity, {"sim_account_id": "money-seat-7"})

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

    def test_checkpoint_resumes_without_mutating_manifest(self):
        manifest = inventory.build_manifest({"rows": [row("active", active=True)]}, "cash-v2",
                                            generated_at="2026-09-14T00:00:00Z")
        original_hash = manifest["manifest_hash"]
        key = manifest["candidates"][0]["key"]
        checkpoint = inventory.checkpoint_for(manifest, {
            key: {"status": "complete", "reason": "worker-ok", "evidence": {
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

    def test_active_assignment_without_identity_fails_closed(self):
        with self.assertRaisesRegex(inventory.InventoryError, "assignment_identity"):
            inventory.normalize_rows([
                row("w1", active=True, assignment_identity={}),
            ], "cash-v2")

    def test_complete_checkpoint_requires_immutable_evidence_identity(self):
        manifest = inventory.build_manifest({"rows": [row("active", active=True)]}, "cash-v2")
        key = manifest["candidates"][0]["key"]
        with self.assertRaisesRegex(inventory.InventoryError, "immutable economic evidence"):
            inventory.checkpoint_for(manifest, {key: {"status": "complete"}})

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


if __name__ == "__main__":
    unittest.main()
