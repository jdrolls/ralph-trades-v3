from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS_DIR))

from incident_observer_preflight import (  # noqa: E402
    FACTS_SQL,
    LIFECYCLE_TABLES,
    MONITORING_CONSTRAINTS,
    TABLE_PRIVILEGES,
    collect_facts,
    evaluate_facts,
)


def passing_facts() -> dict[str, Any]:
    relations = {
        name: {"actual_kind": "r", "owner": "postgres"}
        for name in (*LIFECYCLE_TABLES, "alert_fires")
    }
    relations["alert_fires_id_seq"] = {"actual_kind": "S", "owner": "postgres"}
    return {
        "database": "ralph",
        "port": "5432",
        "relations": relations,
        "constraints": {
            name: {"type": "c", "validated": True, "definition": "CHECK (" + " AND ".join(fragments) + ")"}
            for name, fragments in MONITORING_CONSTRAINTS.items()
        },
        "table_privileges": {
            table: {privilege: True for privilege in privileges}
            for table, privileges in TABLE_PRIVILEGES.items()
        } | {"alert_fires": {privilege: privilege in {"SELECT", "INSERT"} for privilege in (*TABLE_PRIVILEGES["alert_fires"], "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")}},
        "sequence_privileges": {"USAGE": True, "SELECT": False, "UPDATE": False},
        "allocator": {
            "default_uses_expected": True,
            "default_has_one_sequence": True,
            "sequence_owned_by_id": True,
        },
    }


def test_passing_schema_contract_has_no_errors():
    assert evaluate_facts(passing_facts()) == []


def test_missing_lifecycle_table_fails_closed():
    facts = passing_facts()
    facts["relations"].pop("incidents")
    assert "relation_missing:incidents" in evaluate_facts(facts)


def test_wrong_owner_fails_closed():
    facts = passing_facts()
    facts["relations"]["alert_fires"]["owner"] = "ralph"
    assert "relation_owner:alert_fires" in evaluate_facts(facts)


def test_overbroad_alert_fires_privilege_fails_closed():
    facts = passing_facts()
    facts["table_privileges"]["alert_fires"]["DELETE"] = True
    assert "overbroad_privilege:alert_fires:DELETE" in evaluate_facts(facts)


def test_missing_monitoring_constraint_fails_closed():
    facts = passing_facts()
    facts["constraints"].pop("incidents_activation_mode_check")
    assert "constraint:incidents_activation_mode_check" in evaluate_facts(facts)


def test_wrong_source_allocator_fails_closed():
    facts = passing_facts()
    facts["allocator"]["sequence_owned_by_id"] = False
    assert "allocator:sequence_owned_by_id" in evaluate_facts(facts)


def test_collector_uses_one_read_only_catalog_query_with_fake_dbapi():
    facts = passing_facts()

    class Cursor:
        executed: str | None = None

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, query: str):
            self.executed = query

        def fetchone(self):
            return (facts,)

    cursor = Cursor()

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def cursor(self):
            return cursor

    assert collect_facts(Connection) == facts
    assert cursor.executed == FACTS_SQL
    assert FACTS_SQL.lstrip().upper().startswith("WITH")
    assert all(keyword not in FACTS_SQL.upper() for keyword in (" INSERT ", " UPDATE ", " DELETE ", " ALTER ", " GRANT ", " REVOKE "))
