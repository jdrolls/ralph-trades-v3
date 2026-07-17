#!/usr/bin/env python3
"""Export authoritative ``archetype-source/v1`` facts without database writes.

The database supplies mutable facts only.  Archetype identity, canonical JSON,
content hashing, and source validation remain owned by the existing catalog and
snapshot modules.
"""
from __future__ import annotations

import argparse
import importlib.util
import math
import os
import sys
from collections import Counter
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SNAPSHOT_PATH = os.path.join(REPO_ROOT, "scripts", "archetype_catalog_snapshot.py")
_spec = importlib.util.spec_from_file_location("archetype_catalog_export_snapshot", SNAPSHOT_PATH)
snapshot = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(snapshot)
catalog = snapshot.catalog

LOOKAHEAD_DAYS = 14
ROLL_BLOCK_DAYS = 14

SET_TRANSACTION_SQL = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
IDENTITY_SQL = """
/* archetype_catalog_export:identity */
SELECT current_database() AS database_name,
       inet_server_port() AS server_port,
       current_setting('transaction_read_only') AS transaction_read_only,
       current_setting('transaction_isolation') AS transaction_isolation,
       transaction_timestamp() AS transaction_now
"""
INSTRUMENTS_SQL = """
/* archetype_catalog_export:instruments */
SELECT id AS instrument_id, active, tick_value
FROM instruments
ORDER BY id
"""
FIRMS_SQL = """
/* archetype_catalog_export:firms */
SELECT firm
FROM forward_test_config
WHERE enabled = true
ORDER BY firm
"""
ROLLS_SQL = """
/* archetype_catalog_export:rolls */
SELECT i.id AS instrument_id, MIN(rc.roll_date) AS next_roll_date
FROM instruments i
JOIN instrument_roll_calendar rc ON rc.instrument_id = i.id
WHERE i.active = true
  AND rc.roll_date >= CURRENT_DATE
GROUP BY i.id
ORDER BY i.id
"""
WINNERS_SQL = """
/* archetype_catalog_export:winners */
SELECT w.id,
       w.instrument_id,
       w.strategy_type_id,
       w.contract_size,
       w.parameters,
       w.edge_status,
       w.net_profit,
       w.trials_at_discovery,
       w.apex_potential_score,
       r.backtest_end AS backtest_data_end,
       i.active AS instrument_active,
       EXISTS (
         SELECT 1
         FROM forward_test_bench b
         WHERE b.winner_id = w.id
           AND b.status IN ('testing', 'graduated')
       ) AS bench_seated,
       EXISTS (
         SELECT 1
         FROM live_strategies ls
         WHERE ls.winner_id = w.id
           AND ls.is_enabled = true
       ) AS live_seated
FROM winners w
JOIN runs r ON r.id = w.run_id
JOIN instruments i ON i.id = w.instrument_id
WHERE w.net_profit > 0
  AND w.trials_at_discovery > 0
  AND w.apex_potential_score IS NOT NULL
  AND r.backtest_end IS NOT NULL
  AND r.optimization_mode = w.winner_mode
  AND i.active = true
ORDER BY w.id
"""
CURRENT_EVIDENCE_SQL = """
/* archetype_catalog_export:current_evidence */
SELECT av.archetype_key,
       av.key_schema_version,
       av.execution_fingerprint,
       av.fingerprint_schema_version,
       av.status,
       av.lifecycle_status,
       av.reason,
       av.pooled_matched,
       av.pooled_t0,
       av.pooled_regimes,
       av.distinct_seats,
       av.verified_seats,
       av.every_contributor_t0_zero,
       av.source_verifier_run_id,
       av.source_run_at,
       av.source_config_version,
       av.source_threshold_version,
       av.contributing_seat_ids,
       av.contributing_winner_ids,
       av.first_observed_at,
       av.last_observed_at,
       av.last_real_signal_at,
       ev.id AS latest_event_id,
       ev.archetype_key AS latest_event_archetype_key,
       ev.key_schema_version AS latest_event_key_schema_version,
       ev.execution_fingerprint AS latest_event_execution_fingerprint,
       ev.fingerprint_schema_version AS latest_event_fingerprint_schema_version,
       ev.event_type AS latest_event_type,
       ev.resulting_lifecycle AS latest_event_lifecycle,
       ev.status AS latest_event_status,
       ev.supersedes_fingerprint AS latest_event_supersedes_fingerprint,
       ev.reopens_event_id AS latest_event_reopens_event_id,
       ev.idempotency_key AS latest_event_idempotency_key,
       ev.created_at AS latest_event_created_at
FROM archetype_verdicts av
LEFT JOIN LATERAL (
  SELECT e.*
  FROM archetype_certificate_events e
  WHERE e.archetype_key = av.archetype_key
    AND e.key_schema_version = av.key_schema_version
    AND e.execution_fingerprint = av.execution_fingerprint
    AND e.fingerprint_schema_version = av.fingerprint_schema_version
  ORDER BY e.created_at DESC, e.id DESC
  LIMIT 1
) ev ON true
ORDER BY av.archetype_key
"""
CERTIFICATES_SQL = """
/* archetype_catalog_export:certificates */
SELECT id AS certificate_id,
       archetype_key,
       key_schema_version,
       execution_fingerprint,
       fingerprint_schema_version,
       lifecycle_status,
       status,
       reason,
       source_verifier_run_id,
       source_run_at,
       source_config_version,
       source_threshold_version,
       contributing_seat_ids,
       contributing_winner_ids,
       first_observed_at,
       last_observed_at,
       last_real_signal_at,
       superseded_at,
       superseded_by_fingerprint
FROM archetype_certificates
ORDER BY archetype_key, key_schema_version, execution_fingerprint,
         fingerprint_schema_version, id
"""
EVENTS_SQL = """
/* archetype_catalog_export:events */
SELECT id AS event_id,
       certificate_id,
       source_snapshot_id,
       archetype_key,
       key_schema_version,
       execution_fingerprint,
       fingerprint_schema_version,
       event_type,
       resulting_lifecycle,
       status,
       reason,
       source_verifier_run_id,
       source_run_at,
       source_config_version,
       source_threshold_version,
       pooled_matched,
       pooled_t0,
       pooled_regimes,
       distinct_seats,
       verified_seats,
       contributing_seat_ids,
       contributing_winner_ids,
       first_observed_at,
       last_observed_at,
       last_real_signal_at,
       supersedes_fingerprint,
       reopens_event_id,
       idempotency_key,
       created_at
FROM archetype_certificate_events
ORDER BY archetype_key, key_schema_version, execution_fingerprint,
         fingerprint_schema_version, created_at, id
"""

FACT_QUERIES = {
    "instruments": INSTRUMENTS_SQL,
    "firms": FIRMS_SQL,
    "rolls": ROLLS_SQL,
    "winners": WINNERS_SQL,
    "current_evidence": CURRENT_EVIDENCE_SQL,
    "certificates": CERTIFICATES_SQL,
    "events": EVENTS_SQL,
}


class ExportError(RuntimeError):
    """Safe operator-facing exporter failure; messages never contain a URL."""


def _normalize_scalar(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("source contains a non-finite number")
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("source contains a non-finite number")
        return float(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    raise ValueError(f"source contains unsupported value type {type(value).__name__}")


def canonicalize(value: Any) -> Any:
    """Normalize JSON values and recursively sort every list by canonical JSON."""
    if isinstance(value, Mapping):
        return {str(key): canonicalize(item) for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))}
    if isinstance(value, (list, tuple, set)):
        items = [canonicalize(item) for item in value]
        return sorted(items, key=catalog.canonical_json)
    return _normalize_scalar(value)


def _require_mapping(row: Any, authority: str) -> dict[str, Any]:
    if not isinstance(row, Mapping):
        raise ValueError(f"{authority} authority returned a malformed row")
    return dict(row)


def _require_unique(rows: list[dict[str, Any]], authority: str, identity) -> None:
    seen: set[Any] = set()
    for row in rows:
        key = identity(row)
        if key in seen:
            raise ValueError(f"{authority} authority returned duplicate identity {key}")
        seen.add(key)


def _as_datetime(value: Any, *, now: datetime) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, date):
        result = datetime.combine(value, time.min)
    elif isinstance(value, str):
        try:
            result = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError("source contains a malformed temporal value") from exc
    else:
        raise ValueError("source contains a malformed temporal value")
    if result.tzinfo is None and now.tzinfo is not None:
        result = result.replace(tzinfo=now.tzinfo)
    elif result.tzinfo is not None and now.tzinfo is None:
        now = now.replace(tzinfo=result.tzinfo)
    return result


def _lookahead_passes(backtest_end: Any, *, now: datetime) -> bool:
    end = _as_datetime(backtest_end, now=now)
    return end is not None and end < now - timedelta(days=LOOKAHEAD_DAYS)


def _roll_passes(roll_date: Any, *, now: datetime) -> bool:
    next_roll = _as_datetime(roll_date, now=now)
    return next_roll is None or next_roll > now + timedelta(days=ROLL_BLOCK_DAYS)


def _base_qualified(row: Mapping[str, Any]) -> bool:
    try:
        return (
            float(row.get("net_profit")) > 0
            and int(row.get("trials_at_discovery")) > 0
            and row.get("apex_potential_score") is not None
            and row.get("backtest_data_end") is not None
            and row.get("instrument_active") is True
        )
    except (TypeError, ValueError):
        return False


def _already_seated(row: Mapping[str, Any]) -> bool:
    return row.get("bench_seated") is True or row.get("live_seated") is True


def _enrollment_eligible(row: Mapping[str, Any], *, next_roll_date: Any, now: datetime) -> bool:
    return (
        _base_qualified(row)
        and row.get("edge_status") == "edge_validated"
        and not _already_seated(row)
        and _lookahead_passes(row.get("backtest_data_end"), now=now)
        and _roll_passes(next_roll_date, now=now)
    )


def _winner_key(row: Mapping[str, Any]) -> str:
    parameters = row.get("parameters")
    if not isinstance(parameters, Mapping) or "sl_ticks" not in parameters:
        raise ValueError(f"winner {row.get('id')} lacks sl_ticks")
    strategy_type = str(row.get("strategy_type_id") or "")
    return catalog.derive_key({
        "instrument_id": str(row.get("instrument_id") or ""),
        "contract_size": row.get("contract_size"),
        "strategy_type_id": strategy_type,
        "slippage_tier": snapshot._slippage_tier(strategy_type),
        "sl_ticks": parameters["sl_ticks"],
    })


def _normalize_firms(rows: list[dict[str, Any]]) -> list[str]:
    firms: set[str] = set()
    for row in rows:
        value = row.get("firm")
        if not isinstance(value, str) or not value.strip():
            raise ValueError("enabled firm authority contains an empty or malformed firm")
        firms.add(value.strip().lower())
    return sorted(firms)


def _validate_current_evidence(rows: list[dict[str, Any]]) -> None:
    _require_unique(rows, "current evidence", lambda row: row.get("archetype_key"))
    for row in rows:
        key = row.get("archetype_key")
        pair = (row.get("key_schema_version"), row.get("fingerprint_schema_version"))
        if pair != (catalog.KEY_SCHEMA_VERSION, catalog.FINGERPRINT_SCHEMA_VERSION):
            raise ValueError(f"unknown current evidence schema for {key}")
        if row.get("execution_fingerprint") != catalog.execution_fingerprint(str(key)):
            raise ValueError(f"current evidence fingerprint mismatch for {key}")
        if row.get("latest_event_id") is None:
            raise ValueError(f"current exact evidence lacks a certificate event for {key}")
        exact_event = (
            row.get("latest_event_archetype_key"),
            row.get("latest_event_key_schema_version"),
            row.get("latest_event_execution_fingerprint"),
            row.get("latest_event_fingerprint_schema_version"),
        )
        exact_verdict = (key, pair[0], row.get("execution_fingerprint"), pair[1])
        if exact_event != exact_verdict:
            raise ValueError(f"latest certificate event identity mismatch for {key}")
        if not row.get("lifecycle_status") or not row.get("latest_event_lifecycle"):
            raise ValueError(f"current evidence lacks lifecycle identity for {key}")


def _validate_authorities(source: dict[str, Any]) -> None:
    snapshot._validate_source(source)
    _require_unique(source["instruments"], "instrument", lambda row: row.get("instrument_id"))
    _require_unique(source["winners"], "winner", lambda row: row.get("id"))
    if any(not isinstance(firm, str) or firm != firm.strip().lower() for firm in source["firms"]):
        raise ValueError("firm authority is not normalized")
    if len(source["firms"]) != len(set(source["firms"])):
        raise ValueError("firm authority contains duplicates")
    _validate_current_evidence(source["current_evidence"])
    active_ids = {row["instrument_id"] for row in source["instruments"] if row["active"]}
    snapshot._candidate_rows(source, active_ids)


def build_source(facts: Mapping[str, Any], *, transaction_now: datetime) -> dict[str, Any]:
    """Build and validate canonical source content from one transaction's rows."""
    raw: dict[str, list[dict[str, Any]]] = {}
    for name in FACT_QUERIES:
        values = facts.get(name)
        if not isinstance(values, list):
            raise ValueError(f"{name} authority did not return a list")
        raw[name] = [_require_mapping(row, name) for row in values]

    instruments = [{
        "instrument_id": str(row.get("instrument_id") or ""),
        "active": row.get("active"),
        "tick_value": row.get("tick_value"),
    } for row in raw["instruments"]]
    _require_unique(instruments, "instrument", lambda row: row["instrument_id"])
    firms = _normalize_firms(raw["firms"])

    _require_unique(raw["rolls"], "roll", lambda row: row.get("instrument_id"))
    next_roll_by_instrument = {
        str(row.get("instrument_id") or ""): row.get("next_roll_date")
        for row in raw["rolls"]
    }

    _require_unique(raw["winners"], "winner", lambda row: row.get("id"))
    qualified = [row for row in raw["winners"] if _base_qualified(row)]
    volumes = Counter(_winner_key(row) for row in qualified)
    winners = []
    for row in qualified:
        instrument_id = str(row["instrument_id"])
        already_seated = _already_seated(row)
        winners.append({
            "id": str(row["id"]),
            "instrument_id": instrument_id,
            "strategy_type_id": str(row["strategy_type_id"]),
            "contract_size": row.get("contract_size"),
            "parameters": row.get("parameters"),
            "discovery_volume": volumes[_winner_key(row)],
            "edge_status": row.get("edge_status"),
            "backtest_data_end": row.get("backtest_data_end"),
            "net_profit": row.get("net_profit"),
            "trials_at_discovery": row.get("trials_at_discovery"),
            "apex_potential_score": row.get("apex_potential_score"),
            "already_seated": already_seated,
            "enrollment_eligible": _enrollment_eligible(
                row,
                next_roll_date=next_roll_by_instrument.get(instrument_id),
                now=transaction_now,
            ),
        })

    current_evidence = []
    legacy_projection_history = []
    for row in raw["current_evidence"]:
        pair = (row.get("key_schema_version"), row.get("fingerprint_schema_version"))
        if pair == ("archetype-key/legacy-v0", "execution-fingerprint/legacy-v0"):
            legacy_projection_history.append(row)
        elif pair == (catalog.KEY_SCHEMA_VERSION, catalog.FINGERPRINT_SCHEMA_VERSION):
            current_evidence.append(row)
        else:
            raise ValueError(f"unknown current evidence schema for {row.get('archetype_key')}")

    _require_unique(raw["certificates"], "certificate", lambda row: row.get("certificate_id"))
    _require_unique(raw["events"], "certificate event", lambda row: row.get("event_id"))
    certificate_history = raw["certificates"] + raw["events"] + legacy_projection_history
    roll_blocked = sorted(
        instrument_id for instrument_id, roll_date in next_roll_by_instrument.items()
        if not _roll_passes(roll_date, now=transaction_now)
    )

    canonical_instruments = canonicalize(instruments)
    canonical_firms = canonicalize(firms)
    source = canonicalize({
        "source_schema_version": catalog.SOURCE_SCHEMA_VERSION,
        "instrument_snapshot_version": catalog.content_hash(canonical_instruments),
        "firm_matrix_version": catalog.content_hash(canonical_firms),
        "firms": canonical_firms,
        "instruments": canonical_instruments,
        "winners": winners,
        "current_evidence": current_evidence,
        "certificate_history": certificate_history,
        "roll_blocked_instruments": roll_blocked,
    })
    _validate_authorities(source)
    return source


def _fetch_rows(db, statement: str, text_factory) -> list[dict[str, Any]]:
    return [dict(row) for row in db.execute(text_factory(statement)).mappings().all()]


def _verify_identity(row: Mapping[str, Any], expected_database: str) -> tuple[str, int, datetime]:
    database_name = str(row.get("database_name") or "")
    try:
        port = int(row.get("server_port"))
    except (TypeError, ValueError) as exc:
        raise ExportError("database identity returned an invalid server port") from exc
    read_only = str(row.get("transaction_read_only") or "").strip().lower()
    isolation = str(row.get("transaction_isolation") or "").strip().lower().replace("_", " ")
    transaction_now = row.get("transaction_now")
    if database_name != expected_database:
        raise ExportError(f"database identity mismatch: expected {expected_database}, got {database_name}")
    if port <= 0 or port > 65535:
        raise ExportError("database identity returned an invalid server port")
    if read_only not in {"on", "true", "1"}:
        raise ExportError("transaction_read_only verification failed")
    if isolation != "repeatable read":
        raise ExportError("transaction_isolation verification failed")
    if not isinstance(transaction_now, datetime):
        raise ExportError("transaction timestamp verification failed")
    return database_name, port, transaction_now


def export_source(database_url: str, expected_database: str, *, engine_factory=None) -> dict[str, Any]:
    """Read all facts inside exactly one verified read-only transaction."""
    from sqlalchemy import create_engine, text

    factory = engine_factory or create_engine
    engine = factory(database_url)
    try:
        with engine.connect() as db:
            with db.begin():
                db.execute(text(SET_TRANSACTION_SQL))
                identity = db.execute(text(IDENTITY_SQL)).mappings().one()
                database_name, port, transaction_now = _verify_identity(identity, expected_database)
                print(
                    f"database_identity={database_name}:{port} "
                    "transaction_read_only=on transaction_isolation=repeatable_read",
                    file=sys.stderr,
                )
                facts = {
                    name: _fetch_rows(db, statement, text)
                    for name, statement in FACT_QUERIES.items()
                }
                return build_source(facts, transaction_now=transaction_now)
    finally:
        engine.dispose()


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Export deterministic read-only archetype source facts")
    parser.add_argument("--database-url", required=True, help="explicit PostgreSQL SQLAlchemy URL")
    parser.add_argument("--expect-database", required=True, help="exact expected current_database() value")
    parser.add_argument("--output", help="optional source artifact path; default is stdout")
    return parser.parse_args(argv)


def main(argv=None, *, engine_factory=None) -> int:
    args = _parse_args(argv)
    try:
        source = export_source(
            args.database_url,
            args.expect_database,
            engine_factory=engine_factory,
        )
        output = catalog.canonical_json(source) + "\n"
        print(
            "source_counts="
            f"instruments:{len(source['instruments'])},"
            f"firms:{len(source['firms'])},"
            f"winners:{len(source['winners'])},"
            f"current_evidence:{len(source['current_evidence'])},"
            f"certificate_history:{len(source['certificate_history'])},"
            f"roll_blocked_instruments:{len(source['roll_blocked_instruments'])}",
            file=sys.stderr,
        )
        print(
            "source_hashes="
            f"instrument_snapshot:{source['instrument_snapshot_version']},"
            f"firm_matrix:{source['firm_matrix_version']},"
            f"payload:{catalog.content_hash(source)}",
            file=sys.stderr,
        )
        if args.output:
            with open(args.output, "w", encoding="utf-8") as handle:
                handle.write(output)
        else:
            print(output, end="")
        return 0
    except ExportError as exc:
        print(f"archetype_catalog_export_error={exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        # Driver failures may embed connection details in their message.  The
        # exception class is enough for a safe failure while preserving secrets.
        print(f"archetype_catalog_export_error={type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
