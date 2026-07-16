#!/usr/bin/env python3
"""Explicit, dry-run-first persistence for an authoritative catalog snapshot (#1098)."""
from __future__ import annotations

import argparse
import importlib.util
import json
import os

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CATALOG_PATH = os.path.join(REPO_ROOT, "scripts", "archetype_catalog.py")
_spec = importlib.util.spec_from_file_location("archetype_catalog_sync_model", CATALOG_PATH)
catalog = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(catalog)


def _load(path: str) -> dict:
    with open(path, encoding="utf-8") as handle:
        report = json.load(handle)
    catalog.validate_report(report)
    return report


def _apply(report: dict, database_url: str) -> int:
    from sqlalchemy import create_engine, text

    engine = create_engine(database_url)
    with engine.begin() as db:
        database_name, port = db.execute(text("SELECT current_database(), inet_server_port()" )).one()
        print(f"database_identity={database_name}:{port}")
        db.execute(text("SELECT pg_advisory_xact_lock(1098)"))
        snapshot_id = db.execute(text(
            "INSERT INTO archetype_catalog_snapshots (snapshot_hash,catalog_schema_version,key_schema_version,"
            "fingerprint_schema_version,baseline_version,baseline_denominator,current_denominator,denominator_delta,"
            "reconciliation,source_versions,drift,is_current) VALUES ("
            ":snapshot_hash,:catalog_schema,:key_schema,:fp_schema,:baseline_version,:baseline,:current,:delta,"
            "CAST(:reconciliation AS jsonb),CAST(:source_versions AS jsonb),CAST(:drift AS jsonb),false) "
            "ON CONFLICT (snapshot_hash) DO UPDATE SET snapshot_hash=EXCLUDED.snapshot_hash RETURNING id"
        ), {
            "snapshot_hash": report["snapshot_hash"], "catalog_schema": report["catalog_schema_version"],
            "key_schema": report["key_schema_version"], "fp_schema": report["fingerprint_schema_version"],
            "baseline_version": report["baseline_version"], "baseline": report["denominator"]["baseline"],
            "current": report["denominator"]["current"], "delta": report["denominator"]["delta"],
            "reconciliation": json.dumps(report["reconciliation"]),
            "source_versions": json.dumps(report["source_versions"]), "drift": json.dumps(report["drift"]),
        }).scalar_one()
        expected_targets = 0
        for entry in report["entries"]:
            target_ids = entry["target_ids"] or [catalog.content_hash({"key": entry["key"]})]
            expected_targets += len(target_ids)
            for target_id in target_ids:
                db.execute(text(
                    "INSERT INTO archetype_catalog_targets (snapshot_id,target_id,archetype_key,key_schema_version,"
                    "execution_fingerprint,fingerprint_schema_version,strategy_types,instrument_ids,lifecycle_status,lane,"
                    "primary_blocker,blockers,candidate_supply,edge_validated_supply,contributing_seat_ids,contributing_winner_ids) "
                    "VALUES (:snapshot_id,:target_id,:key,:key_schema,:fingerprint,:fp_schema,CAST(:strategies AS jsonb),"
                    "CAST(:instruments AS jsonb),:state,:lane,:blocker,CAST(:blockers AS jsonb),:supply,:edge_supply,"
                    "CAST(:seat_ids AS jsonb),CAST(:winner_ids AS jsonb)) ON CONFLICT (snapshot_id,target_id) DO NOTHING"
                ), {
                    "snapshot_id": snapshot_id, "target_id": target_id, "key": entry["key"],
                    "key_schema": entry["key_schema_version"], "fingerprint": entry["execution_fingerprint"],
                    "fp_schema": entry["fingerprint_schema_version"],
                    "strategies": json.dumps(entry["strategy_types"]), "instruments": json.dumps(entry["instrument_ids"]),
                    "state": entry["state"], "lane": entry["lane"], "blocker": entry["blocker"],
                    "blockers": json.dumps(entry["blockers"]), "supply": entry["supply"],
                    "edge_supply": entry["edge_validated_supply"],
                    "seat_ids": json.dumps(entry["contributing_seat_ids"]),
                    "winner_ids": json.dumps(entry["contributing_winner_ids"]),
                })
        persisted = db.execute(text(
            "SELECT COUNT(*) FROM archetype_catalog_targets WHERE snapshot_id=:snapshot_id"
        ), {"snapshot_id": snapshot_id}).scalar_one()
        if int(persisted) != expected_targets:
            raise RuntimeError("persisted target count does not match complete snapshot")
        db.execute(text("UPDATE archetype_catalog_snapshots SET is_current=false WHERE is_current=true AND id<>:id"), {"id": snapshot_id})
        db.execute(text("UPDATE archetype_catalog_snapshots SET is_current=true WHERE id=:id"), {"id": snapshot_id})
    return snapshot_id


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Validate or explicitly persist an archetype catalog snapshot")
    parser.add_argument("snapshot")
    parser.add_argument("--apply", action="store_true", help="persist after validation; default is dry-run")
    parser.add_argument("--database-url", help="required with --apply")
    parser.add_argument("--confirm-hash", help="must exactly match snapshot_hash with --apply")
    args = parser.parse_args(argv)
    report = _load(args.snapshot)
    print(
        f"snapshot_hash={report['snapshot_hash']} denominator={report['denominator']['current']} "
        f"delta={report['denominator']['delta']} mode={'apply' if args.apply else 'dry-run'}"
    )
    if not args.apply:
        return 0
    if not args.database_url:
        raise SystemExit("--database-url is required with --apply")
    if args.confirm_hash != report["snapshot_hash"]:
        raise SystemExit("--confirm-hash must exactly match the validated snapshot hash")
    snapshot_id = _apply(report, args.database_url)
    print(f"catalog_snapshot_applied id={snapshot_id} hash={report['snapshot_hash']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
