#!/usr/bin/env python3
"""Explicit, dry-run-first persistence for an authoritative catalog snapshot (#1098)."""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from uuid import UUID

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CATALOG_PATH = os.path.join(REPO_ROOT, "scripts", "archetype_catalog.py")
_spec = importlib.util.spec_from_file_location("archetype_catalog_sync_model", CATALOG_PATH)
catalog = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(catalog)


# #1099: an unattended nightly publication has no human reviewing the hash, so it
# only proceeds inside a shape envelope. Anything outside it is refused and left
# for a reviewed apply — the published catalog then stays put and the allocator
# correctly reports catalog_stale.
UNATTENDED_MAX_SHRINK_PCT = 10
UNATTENDED_REFUSAL_EXIT = 9


class UnattendedPublicationRefused(RuntimeError):
    """The snapshot is valid but outside the scheduled publication envelope."""


def evaluate_unattended_envelope(report: dict, current: dict | None) -> list[str]:
    """Return the sorted violations that forbid publishing `report` unattended.

    `current` describes the currently published snapshot: its three schema
    versions, its ``current_denominator`` and its persisted ``target_count``.
    ``None`` means nothing is published yet — a first publication is always a
    reviewed operator action.
    """
    if not current:
        return ["no_current_snapshot"]
    violations: list[str] = []
    for field in ("catalog_schema_version", "key_schema_version", "fingerprint_schema_version"):
        if report.get(field) != current.get(field):
            violations.append(f"{field}_changed")
    new_targets = sum(len(entry["targets"]) for entry in report["entries"])
    if new_targets <= 0:
        violations.append("empty_catalog")
    published_targets = int(current.get("target_count") or 0)
    # Integer comparison: a float ratio would make the boundary depend on rounding.
    if published_targets > 0 and new_targets * 100 < published_targets * (100 - UNATTENDED_MAX_SHRINK_PCT):
        violations.append("target_count_shrink")
    new_denominator = int(report["denominator"]["current"])
    published_denominator = int(current.get("current_denominator") or 0)
    if published_denominator > 0 and new_denominator * 100 < published_denominator * (100 - UNATTENDED_MAX_SHRINK_PCT):
        violations.append("denominator_shrink")
    return sorted(violations)


def _load(path: str) -> dict:
    with open(path, encoding="utf-8") as handle:
        report = json.load(handle)
    catalog.validate_report(report)
    return report


def _uuid_map(value: object, *, name: str, target_id: str) -> list[str]:
    if not isinstance(value, list) or value != sorted(set(value)):
        raise ValueError(f"{name} must be a sorted unique list for target {target_id}")
    if not all(isinstance(item, str) for item in value):
        raise ValueError(f"{name} must contain UUID strings for target {target_id}")
    try:
        return [str(UUID(item)) for item in value]
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError(f"{name} must contain UUID strings for target {target_id}") from exc


def _target_params(report: dict) -> list[dict]:
    """Flatten canonical exact target maps and reject unsafe publication input."""
    params: list[dict] = []
    for entry in report["entries"]:
        for target in entry["targets"]:
            target_id = target["target_id"]
            identity = target["target_identity"]
            if catalog.target_id_for_identity(identity) != target_id:
                raise ValueError(f"target id does not rehash for {target_id}")
            candidates = _uuid_map(target["candidate_winner_ids"], name="candidate_winner_ids", target_id=target_id)
            edge_candidates = _uuid_map(target["edge_candidate_winner_ids"], name="edge_candidate_winner_ids", target_id=target_id)
            if target["candidate_supply"] != len(candidates) or target["edge_validated_supply"] != len(edge_candidates):
                raise ValueError(f"candidate count does not match map for target {target_id}")
            if target["candidate_supply"] > 0 and not candidates:
                raise ValueError(f"positive candidate supply has no candidate map for target {target_id}")
            if target["edge_validated_supply"] > 0 and not edge_candidates:
                raise ValueError(f"positive edge candidate supply has no candidate map for target {target_id}")
            if set(edge_candidates) - set(candidates):
                raise ValueError(f"edge candidate map is not scoped to candidate map for target {target_id}")
            params.append({
                "target_id": target_id, "identity": json.dumps(identity),
                "strategy_type_id": identity["strategy_type_id"], "instrument_id": identity["instrument_id"],
                "contract_scale": identity["contract_scale"], "bracket_band": identity["bracket_band"],
                "candidate_winner_ids": json.dumps(candidates),
                "edge_candidate_winner_ids": json.dumps(edge_candidates),
                "candidate_supply": target["candidate_supply"],
                "edge_validated_supply": target["edge_validated_supply"],
                "lifecycle_status": target["lifecycle_status"],
                "lane": target["lane"],
                "primary_blocker": target["primary_blocker"],
                "blockers": target["blockers"],
                "identity_unavailable": False,
                "entry": entry,
            })
    return params


def _verify_persisted_targets(db, snapshot_id: int, expected: list[dict]) -> None:
    from sqlalchemy import text
    rows = db.execute(text(
        "SELECT target_id,target_identity,strategy_type_id,instrument_id,contract_scale,bracket_band,"
        "candidate_winner_ids,edge_candidate_winner_ids,candidate_supply,edge_validated_supply,identity_unavailable "
        "FROM archetype_catalog_targets WHERE snapshot_id=:snapshot_id ORDER BY target_id"
    ), {"snapshot_id": snapshot_id}).mappings().all()
    if len(rows) != len(expected):
        raise RuntimeError("persisted exact target count does not match complete snapshot")
    for row in rows:
        target_id = row["target_id"]
        if row["identity_unavailable"]:
            raise RuntimeError(f"persisted target identity is unavailable for {target_id}; republish is required")
        identity = row["target_identity"]
        if not isinstance(identity, dict) or catalog.target_id_for_identity(identity) != target_id:
            raise RuntimeError(f"persisted target id does not rehash for {target_id}")
        for field in catalog.TARGET_IDENTITY_FIELDS:
            if row[field] != identity[field]:
                raise RuntimeError(f"persisted scalar identity mismatch for {target_id}")
        candidates = _uuid_map(row["candidate_winner_ids"], name="candidate_winner_ids", target_id=target_id)
        edge_candidates = _uuid_map(row["edge_candidate_winner_ids"], name="edge_candidate_winner_ids", target_id=target_id)
        if row["candidate_supply"] != len(candidates) or row["edge_validated_supply"] != len(edge_candidates):
            raise RuntimeError(f"persisted candidate count mismatch for {target_id}")
        if (row["candidate_supply"] > 0 and not candidates) or (row["edge_validated_supply"] > 0 and not edge_candidates):
            raise RuntimeError(f"persisted positive supply has empty candidate map for {target_id}")
        if set(edge_candidates) - set(candidates):
            raise RuntimeError(f"persisted edge candidate map is not scoped for {target_id}")


def _apply(
    report: dict,
    database_url: str,
    *,
    expected_database: str,
    expected_current_hash: str,
    unattended: bool = False,
) -> tuple[int, bool]:
    from sqlalchemy import create_engine, text

    target_params = _target_params(report)
    engine = create_engine(database_url)
    with engine.begin() as db:
        database_name, port = db.execute(text("SELECT current_database(), inet_server_port()" )).one()
        print(f"database_identity={database_name}:{port}")
        if database_name != expected_database:
            raise RuntimeError(f"database identity mismatch: expected {expected_database}, got {database_name}")
        db.execute(text("SELECT pg_advisory_xact_lock(1098)"))
        prior = db.execute(text(
            "SELECT id,snapshot_hash,catalog_schema_version,key_schema_version,fingerprint_schema_version,"
            "current_denominator FROM archetype_catalog_snapshots WHERE is_current=true"
        )).mappings().first()
        actual_current_hash = prior["snapshot_hash"] if prior else "none"
        # `auto` resolves the compare-and-swap target inside the advisory lock. It is
        # accepted only for unattended runs, where no human read a hash to quote back;
        # the lock still serialises publication and the envelope below still applies.
        if expected_current_hash == "auto":
            if not unattended:
                raise RuntimeError("--expect-current-hash auto requires --unattended")
            expected_current_hash = actual_current_hash
        if actual_current_hash != expected_current_hash:
            raise RuntimeError(
                f"current snapshot changed: expected {expected_current_hash}, got {actual_current_hash}"
            )
        if unattended:
            # Identical content is a no-op, not a republication: the pointer already
            # names this exact snapshot, so writing again would only churn rows.
            if actual_current_hash == report["snapshot_hash"]:
                return int(prior["id"]), False
            published = None if prior is None else {
                **dict(prior),
                "target_count": int(db.execute(text(
                    "SELECT count(*) FROM archetype_catalog_targets WHERE snapshot_id=:snapshot_id"
                ), {"snapshot_id": prior["id"]}).scalar_one()),
            }
            violations = evaluate_unattended_envelope(report, published)
            if violations:
                raise UnattendedPublicationRefused(
                    "unattended publication envelope refused: " + ",".join(violations)
                )
        snapshot_id = db.execute(text(
            "INSERT INTO archetype_catalog_snapshots (snapshot_hash,catalog_schema_version,key_schema_version,"
            "fingerprint_schema_version,baseline_version,baseline_denominator,current_denominator,denominator_delta,"
            "reconciliation,source_versions,drift,is_current) VALUES ("
            ":snapshot_hash,:catalog_schema,:key_schema,:fp_schema,:baseline_version,:baseline,:current,:delta,"
            "CAST(:reconciliation AS jsonb),CAST(:source_versions AS jsonb),CAST(:drift AS jsonb),false) "
            "ON CONFLICT (snapshot_hash) DO UPDATE SET "
            "catalog_schema_version=EXCLUDED.catalog_schema_version,key_schema_version=EXCLUDED.key_schema_version,"
            "fingerprint_schema_version=EXCLUDED.fingerprint_schema_version,baseline_version=EXCLUDED.baseline_version,"
            "baseline_denominator=EXCLUDED.baseline_denominator,current_denominator=EXCLUDED.current_denominator,"
            "denominator_delta=EXCLUDED.denominator_delta,reconciliation=EXCLUDED.reconciliation,"
            "source_versions=EXCLUDED.source_versions,drift=EXCLUDED.drift RETURNING id"
        ), {
            "snapshot_hash": report["snapshot_hash"], "catalog_schema": report["catalog_schema_version"],
            "key_schema": report["key_schema_version"], "fp_schema": report["fingerprint_schema_version"],
            "baseline_version": report["baseline_version"], "baseline": report["denominator"]["baseline"],
            "current": report["denominator"]["current"], "delta": report["denominator"]["delta"],
            "reconciliation": json.dumps(report["reconciliation"]),
            "source_versions": json.dumps(report["source_versions"]), "drift": json.dumps(report["drift"]),
        }).scalar_one()
        persisted_params = []
        for target in target_params:
            entry = target["entry"]
            persisted_params.append({
                    "snapshot_id": snapshot_id, "target_id": target["target_id"], "key": entry["key"],
                    "key_schema": entry["key_schema_version"], "fingerprint": entry["execution_fingerprint"],
                    "fp_schema": entry["fingerprint_schema_version"],
                    "strategies": json.dumps(entry["strategy_types"]), "instruments": json.dumps(entry["instrument_ids"]),
                    "state": target["lifecycle_status"], "lane": target["lane"], "blocker": target["primary_blocker"],
                    "blockers": json.dumps(target["blockers"]), "supply": target["candidate_supply"],
                    "edge_supply": target["edge_validated_supply"],
                    "seat_ids": json.dumps(entry["contributing_seat_ids"]),
                    "winner_ids": json.dumps(entry["contributing_winner_ids"]),
                    "identity": target["identity"], "strategy_type_id": target["strategy_type_id"],
                    "instrument_id": target["instrument_id"], "contract_scale": target["contract_scale"],
                    "bracket_band": target["bracket_band"],
                    "candidate_winner_ids": target["candidate_winner_ids"],
                    "edge_candidate_winner_ids": target["edge_candidate_winner_ids"],
                    "identity_unavailable": target["identity_unavailable"],
                })
        target_upsert = text(
            "INSERT INTO archetype_catalog_targets (snapshot_id,target_id,archetype_key,key_schema_version,"
            "execution_fingerprint,fingerprint_schema_version,strategy_types,instrument_ids,lifecycle_status,lane,"
            "primary_blocker,blockers,candidate_supply,edge_validated_supply,contributing_seat_ids,contributing_winner_ids,"
            "target_identity,strategy_type_id,instrument_id,contract_scale,bracket_band,candidate_winner_ids,"
            "edge_candidate_winner_ids,identity_unavailable) "
            "VALUES (:snapshot_id,:target_id,:key,:key_schema,:fingerprint,:fp_schema,CAST(:strategies AS jsonb),"
            "CAST(:instruments AS jsonb),:state,:lane,:blocker,CAST(:blockers AS jsonb),:supply,:edge_supply,"
            "CAST(:seat_ids AS jsonb),CAST(:winner_ids AS jsonb),CAST(:identity AS jsonb),:strategy_type_id,:instrument_id,"
            ":contract_scale,:bracket_band,CAST(:candidate_winner_ids AS jsonb),CAST(:edge_candidate_winner_ids AS jsonb),"
            ":identity_unavailable) ON CONFLICT (snapshot_id,target_id) DO UPDATE SET "
            "archetype_key=EXCLUDED.archetype_key,key_schema_version=EXCLUDED.key_schema_version,"
            "execution_fingerprint=EXCLUDED.execution_fingerprint,fingerprint_schema_version=EXCLUDED.fingerprint_schema_version,"
            "strategy_types=EXCLUDED.strategy_types,instrument_ids=EXCLUDED.instrument_ids,"
            "lifecycle_status=EXCLUDED.lifecycle_status,lane=EXCLUDED.lane,primary_blocker=EXCLUDED.primary_blocker,"
            "blockers=EXCLUDED.blockers,candidate_supply=EXCLUDED.candidate_supply,"
            "edge_validated_supply=EXCLUDED.edge_validated_supply,contributing_seat_ids=EXCLUDED.contributing_seat_ids,"
            "contributing_winner_ids=EXCLUDED.contributing_winner_ids,target_identity=EXCLUDED.target_identity,"
            "strategy_type_id=EXCLUDED.strategy_type_id,instrument_id=EXCLUDED.instrument_id,"
            "contract_scale=EXCLUDED.contract_scale,bracket_band=EXCLUDED.bracket_band,"
            "candidate_winner_ids=EXCLUDED.candidate_winner_ids,"
            "edge_candidate_winner_ids=EXCLUDED.edge_candidate_winner_ids,"
            "identity_unavailable=EXCLUDED.identity_unavailable"
        )
        db.execute(target_upsert, persisted_params)
        expected_targets = len(persisted_params)
        persisted = db.execute(text(
            "SELECT COUNT(*) FROM archetype_catalog_targets WHERE snapshot_id=:snapshot_id"
        ), {"snapshot_id": snapshot_id}).scalar_one()
        if int(persisted) != expected_targets:
            raise RuntimeError("persisted target count does not match complete snapshot")
        _verify_persisted_targets(db, snapshot_id, target_params)
        db.execute(text("UPDATE archetype_catalog_snapshots SET is_current=false WHERE is_current=true AND id<>:id"), {"id": snapshot_id})
        db.execute(text("UPDATE archetype_catalog_snapshots SET is_current=true WHERE id=:id"), {"id": snapshot_id})
    return snapshot_id, True


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Validate or explicitly persist an archetype catalog snapshot")
    parser.add_argument("snapshot")
    parser.add_argument("--apply", action="store_true", help="persist after validation; default is dry-run")
    parser.add_argument("--database-url", help="required with --apply")
    parser.add_argument("--expect-database", help="required with --apply; exact current_database() value")
    parser.add_argument(
        "--expect-current-hash",
        help="required with --apply; use 'none' for first publication, or 'auto' with --unattended",
    )
    parser.add_argument("--confirm-hash", help="must exactly match snapshot_hash with --apply")
    parser.add_argument(
        "--unattended",
        action="store_true",
        help="scheduled publication with no hash review: enforces the shape envelope and allows --expect-current-hash auto",
    )
    args = parser.parse_args(argv)
    report = _load(args.snapshot)
    # Validate exact target maps before opening a write-capable database connection.
    _target_params(report)
    print(
        f"snapshot_hash={report['snapshot_hash']} denominator={report['denominator']['current']} "
        f"delta={report['denominator']['delta']} mode={'apply' if args.apply else 'dry-run'}"
    )
    if args.unattended and not args.apply:
        raise SystemExit("--unattended requires --apply")
    if not args.apply:
        return 0
    if not args.database_url:
        raise SystemExit("--database-url is required with --apply")
    if not args.expect_database:
        raise SystemExit("--expect-database is required with --apply")
    if not args.expect_current_hash:
        raise SystemExit("--expect-current-hash is required with --apply")
    if args.expect_current_hash == "auto" and not args.unattended:
        raise SystemExit("--expect-current-hash auto requires --unattended")
    if args.confirm_hash != report["snapshot_hash"]:
        raise SystemExit("--confirm-hash must exactly match the validated snapshot hash")
    if args.unattended:
        print(f"publication_mode=unattended max_shrink_pct={UNATTENDED_MAX_SHRINK_PCT}")
    try:
        snapshot_id, applied = _apply(
            report,
            args.database_url,
            expected_database=args.expect_database,
            expected_current_hash=args.expect_current_hash,
            unattended=args.unattended,
        )
    except UnattendedPublicationRefused as exc:
        print(str(exc), file=sys.stderr)
        return UNATTENDED_REFUSAL_EXIT
    outcome = "applied" if applied else "unchanged"
    print(f"catalog_snapshot_{outcome} id={snapshot_id} hash={report['snapshot_hash']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
