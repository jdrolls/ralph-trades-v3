#!/usr/bin/env python3
"""Read-only activation contract check for the incident observer.

The observer and autodeploy invoke this module before an observer run can be
scheduled.  It intentionally shares ``incident_observer._db_connect`` so its
connection settings cannot drift from the runtime's settings.
"""
from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from typing import Any, Callable

from incident_observer import _db_connect

LIFECYCLE_TABLES = (
    "incidents",
    "alert_observations",
    "incident_intake_checkpoints",
    "incident_ownership_leases",
    "remediation_attempts",
    "consequential_actions",
    "incident_verification_evidence",
    "incident_escalations",
    "incident_intake_runs",
)

# A named CHECK alone is not sufficient: an altered CHECK (TRUE) would preserve
# the name while removing the monitoring-only boundary.  Each required entry
# therefore carries fragments that must still occur in its catalog definition.
MONITORING_CONSTRAINTS: dict[str, tuple[str, ...]] = {
    "incidents_activation_mode_check": ("activation_mode", "monitoring_only"),
    "alert_observations_ingestion_mode_check": ("ingestion_mode", "monitoring_only"),
    "alert_observations_activation_mode_check": ("activation_mode", "monitoring_only"),
    "incident_intake_checkpoints_name_check": ("checkpoint_name", "monitoring_only_alert_fires_v1"),
    "incident_ownership_leases_mode_check": ("activation_mode", "monitoring_only"),
    "remediation_attempts_mode_check": ("activation_mode", "monitoring_only"),
    "consequential_actions_mode_check": ("activation_mode", "monitoring_only"),
    "incident_verification_evidence_mode_check": ("activation_mode", "monitoring_only"),
    "incident_escalations_mode_check": ("activation_mode", "monitoring_only"),
    "incident_intake_runs_mode_check": ("activation_mode", "monitoring_only"),
}

TABLE_PRIVILEGES: dict[str, tuple[str, ...]] = {
    "alert_fires": ("SELECT", "INSERT"),
    "incidents": ("SELECT", "INSERT", "UPDATE"),
    "alert_observations": ("SELECT", "INSERT"),
    "incident_intake_checkpoints": ("SELECT", "INSERT", "UPDATE"),
    "remediation_attempts": ("SELECT", "INSERT"),
    "consequential_actions": ("SELECT", "INSERT"),
    "incident_verification_evidence": ("SELECT", "INSERT"),
    "incident_intake_runs": ("INSERT",),
}
ALERT_FIRES_FORBIDDEN_PRIVILEGES = ("UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
SEQUENCE_FORBIDDEN_PRIVILEGES = ("SELECT", "UPDATE")

# One catalog-only SELECT returns every fact the pure evaluator needs.  No SQL
# issued by this module changes data, DDL, grants, transaction state, or locks.
FACTS_SQL = """
WITH expected_relations(name, kind) AS (
  VALUES
    ('alert_fires', 'r'), ('alert_fires_id_seq', 'S'),
    ('incidents', 'r'), ('alert_observations', 'r'),
    ('incident_intake_checkpoints', 'r'), ('incident_ownership_leases', 'r'),
    ('remediation_attempts', 'r'), ('consequential_actions', 'r'),
    ('incident_verification_evidence', 'r'), ('incident_escalations', 'r'),
    ('incident_intake_runs', 'r')
), relations AS (
  SELECT e.name, e.kind, c.relkind, pg_get_userbyid(c.relowner) AS owner
  FROM expected_relations e
  LEFT JOIN pg_namespace n ON n.nspname = 'public'
  LEFT JOIN pg_class c ON c.relnamespace = n.oid AND c.relname = e.name
), constraint_facts AS (
  SELECT conname, contype, convalidated, pg_get_constraintdef(oid) AS definition
  FROM pg_constraint
  WHERE connamespace = 'public'::regnamespace
), allocator AS (
  SELECT
    EXISTS (
      SELECT 1 FROM pg_attrdef ad
      JOIN pg_class t ON t.oid = ad.adrelid
      JOIN pg_namespace n ON n.oid = t.relnamespace
      JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = ad.adnum
      JOIN pg_depend d ON d.classid = 'pg_attrdef'::regclass AND d.objid = ad.oid
        AND d.objsubid = 0 AND d.refclassid = 'pg_class'::regclass AND d.deptype = 'n'
      JOIN pg_class s ON s.oid = d.refobjid
      WHERE n.nspname = 'public' AND t.relname = 'alert_fires' AND a.attname = 'id'
        AND s.relname = 'alert_fires_id_seq' AND s.relnamespace = 'public'::regnamespace
    ) AS default_uses_expected,
    (SELECT count(*) FROM pg_attrdef ad
      JOIN pg_class t ON t.oid = ad.adrelid
      JOIN pg_namespace n ON n.oid = t.relnamespace
      JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = ad.adnum
      JOIN pg_depend d ON d.classid = 'pg_attrdef'::regclass AND d.objid = ad.oid
        AND d.objsubid = 0 AND d.refclassid = 'pg_class'::regclass AND d.deptype = 'n'
      JOIN pg_class s ON s.oid = d.refobjid AND s.relkind = 'S'
      WHERE n.nspname = 'public' AND t.relname = 'alert_fires' AND a.attname = 'id') = 1
      AS default_has_one_sequence,
    EXISTS (
      SELECT 1 FROM pg_depend d
      JOIN pg_class s ON s.oid = d.objid AND s.relkind = 'S'
      JOIN pg_class t ON t.oid = d.refobjid
      JOIN pg_namespace n ON n.oid = t.relnamespace
      JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = d.refobjsubid
      WHERE d.classid = 'pg_class'::regclass AND d.refclassid = 'pg_class'::regclass
        AND d.deptype = 'a' AND n.nspname = 'public' AND t.relname = 'alert_fires'
        AND a.attname = 'id' AND s.relname = 'alert_fires_id_seq'
        AND s.relnamespace = 'public'::regnamespace
    ) AS sequence_owned_by_id
)
SELECT jsonb_build_object(
  'database', current_database(),
  'port', current_setting('port'),
  'relations', (SELECT jsonb_object_agg(name, jsonb_build_object('kind', kind, 'actual_kind', relkind, 'owner', owner)) FROM relations),
  'constraints', (SELECT jsonb_object_agg(conname, jsonb_build_object('type', contype, 'validated', convalidated, 'definition', definition)) FROM constraint_facts),
  'table_privileges', jsonb_build_object(
    'alert_fires', jsonb_build_object('SELECT', has_table_privilege('ralph', 'public.alert_fires', 'SELECT'), 'INSERT', has_table_privilege('ralph', 'public.alert_fires', 'INSERT'), 'UPDATE', has_table_privilege('ralph', 'public.alert_fires', 'UPDATE'), 'DELETE', has_table_privilege('ralph', 'public.alert_fires', 'DELETE'), 'TRUNCATE', has_table_privilege('ralph', 'public.alert_fires', 'TRUNCATE'), 'REFERENCES', has_table_privilege('ralph', 'public.alert_fires', 'REFERENCES'), 'TRIGGER', has_table_privilege('ralph', 'public.alert_fires', 'TRIGGER')),
    'incidents', jsonb_build_object('SELECT', has_table_privilege('ralph', 'public.incidents', 'SELECT'), 'INSERT', has_table_privilege('ralph', 'public.incidents', 'INSERT'), 'UPDATE', has_table_privilege('ralph', 'public.incidents', 'UPDATE')),
    'alert_observations', jsonb_build_object('SELECT', has_table_privilege('ralph', 'public.alert_observations', 'SELECT'), 'INSERT', has_table_privilege('ralph', 'public.alert_observations', 'INSERT')),
    'incident_intake_checkpoints', jsonb_build_object('SELECT', has_table_privilege('ralph', 'public.incident_intake_checkpoints', 'SELECT'), 'INSERT', has_table_privilege('ralph', 'public.incident_intake_checkpoints', 'INSERT'), 'UPDATE', has_table_privilege('ralph', 'public.incident_intake_checkpoints', 'UPDATE')),
    'remediation_attempts', jsonb_build_object('SELECT', has_table_privilege('ralph', 'public.remediation_attempts', 'SELECT'), 'INSERT', has_table_privilege('ralph', 'public.remediation_attempts', 'INSERT')),
    'consequential_actions', jsonb_build_object('SELECT', has_table_privilege('ralph', 'public.consequential_actions', 'SELECT'), 'INSERT', has_table_privilege('ralph', 'public.consequential_actions', 'INSERT')),
    'incident_verification_evidence', jsonb_build_object('SELECT', has_table_privilege('ralph', 'public.incident_verification_evidence', 'SELECT'), 'INSERT', has_table_privilege('ralph', 'public.incident_verification_evidence', 'INSERT')),
    'incident_intake_runs', jsonb_build_object('INSERT', has_table_privilege('ralph', 'public.incident_intake_runs', 'INSERT'))
  ),
  'sequence_privileges', jsonb_build_object('USAGE', has_sequence_privilege('ralph', 'public.alert_fires_id_seq', 'USAGE'), 'SELECT', has_sequence_privilege('ralph', 'public.alert_fires_id_seq', 'SELECT'), 'UPDATE', has_sequence_privilege('ralph', 'public.alert_fires_id_seq', 'UPDATE')),
  'allocator', (SELECT jsonb_build_object('default_uses_expected', default_uses_expected, 'default_has_one_sequence', default_has_one_sequence, 'sequence_owned_by_id', sequence_owned_by_id) FROM allocator)
) AS facts;
"""


def evaluate_facts(facts: Mapping[str, Any]) -> list[str]:
    """Return stable machine-safe failure codes for a catalog fact snapshot."""
    errors: list[str] = []
    if facts.get("database") != "ralph":
        errors.append("database_identity")
    if str(facts.get("port")) != "5432":
        errors.append("database_port")

    relations = facts.get("relations") if isinstance(facts.get("relations"), Mapping) else {}
    for table in (*LIFECYCLE_TABLES, "alert_fires"):
        relation = relations.get(table) if isinstance(relations, Mapping) else None
        if not isinstance(relation, Mapping) or relation.get("actual_kind") != "r":
            errors.append(f"relation_missing:{table}")
        elif relation.get("owner") != "postgres":
            errors.append(f"relation_owner:{table}")
    sequence = relations.get("alert_fires_id_seq") if isinstance(relations, Mapping) else None
    if not isinstance(sequence, Mapping) or sequence.get("actual_kind") != "S":
        errors.append("relation_missing:alert_fires_id_seq")
    elif sequence.get("owner") != "postgres":
        errors.append("relation_owner:alert_fires_id_seq")

    constraints = facts.get("constraints") if isinstance(facts.get("constraints"), Mapping) else {}
    for name, fragments in MONITORING_CONSTRAINTS.items():
        constraint = constraints.get(name) if isinstance(constraints, Mapping) else None
        definition = str(constraint.get("definition", "")) if isinstance(constraint, Mapping) else ""
        if not isinstance(constraint, Mapping) or constraint.get("type") != "c" or not constraint.get("validated") or not all(fragment in definition for fragment in fragments):
            errors.append(f"constraint:{name}")

    table_privileges = facts.get("table_privileges") if isinstance(facts.get("table_privileges"), Mapping) else {}
    for table, privileges in TABLE_PRIVILEGES.items():
        granted = table_privileges.get(table) if isinstance(table_privileges, Mapping) else None
        for privilege in privileges:
            if not isinstance(granted, Mapping) or granted.get(privilege) is not True:
                errors.append(f"privilege:{table}:{privilege}")
    alert_privileges = table_privileges.get("alert_fires") if isinstance(table_privileges, Mapping) else None
    for privilege in ALERT_FIRES_FORBIDDEN_PRIVILEGES:
        if isinstance(alert_privileges, Mapping) and alert_privileges.get(privilege) is True:
            errors.append(f"overbroad_privilege:alert_fires:{privilege}")

    sequence_privileges = facts.get("sequence_privileges") if isinstance(facts.get("sequence_privileges"), Mapping) else {}
    if not isinstance(sequence_privileges, Mapping) or sequence_privileges.get("USAGE") is not True:
        errors.append("privilege:alert_fires_id_seq:USAGE")
    for privilege in SEQUENCE_FORBIDDEN_PRIVILEGES:
        if isinstance(sequence_privileges, Mapping) and sequence_privileges.get(privilege) is True:
            errors.append(f"overbroad_privilege:alert_fires_id_seq:{privilege}")

    allocator = facts.get("allocator") if isinstance(facts.get("allocator"), Mapping) else {}
    for check in ("default_uses_expected", "default_has_one_sequence", "sequence_owned_by_id"):
        if not isinstance(allocator, Mapping) or allocator.get(check) is not True:
            errors.append(f"allocator:{check}")
    return errors


def collect_facts(connection_factory: Callable[[], Any] = _db_connect) -> Mapping[str, Any]:
    """Collect a single read-only catalog snapshot through the runtime connector."""
    with connection_factory() as connection:
        with connection.cursor() as cursor:
            cursor.execute(FACTS_SQL)
            row = cursor.fetchone()
    if row is None or row[0] is None or not isinstance(row[0], Mapping):
        raise RuntimeError("preflight_catalog_response")
    return row[0]


def main() -> int:
    try:
        errors = evaluate_facts(collect_facts())
    except Exception as exc:  # Connection and malformed catalog responses fail closed.
        print(json.dumps({"status": "fail", "errors": [f"preflight_error:{type(exc).__name__}"]}, sort_keys=True))
        return 1
    if errors:
        print(json.dumps({"status": "fail", "errors": errors}, sort_keys=True))
        return 1
    print(json.dumps({"status": "pass", "checks": "incident_observer_schema_v1"}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
