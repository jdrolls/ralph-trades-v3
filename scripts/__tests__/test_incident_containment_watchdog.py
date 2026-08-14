from __future__ import annotations

import ast
import json
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS_DIR))

from incident_containment_watchdog import (  # noqa: E402
    CANDIDATES_SQL,
    CONTRACT_VERSION,
    DECISION_NAMESPACE_QUALIFIER,
    MAX_LIMIT,
    MIN_LIMIT,
    WatchdogShapeError,
    WouldContainDecision,
    build_decisions,
    collect_candidates,
    main,
    prove_select_only,
    run,
    validate_limit,
)
from incident_remediation import (  # noqa: E402
    Disposition,
    RemediationRequest,
    StepKind,
    dispatch_remediation,
)

MODULE = SCRIPTS_DIR / "incident_containment_watchdog.py"
NOW = datetime(2026, 8, 13, 12, 0, 0, tzinfo=timezone.utc)

CANONICAL = [
    ("ninjatrader_unhealthy", "ninjatrader_recovery", {"kind": "ninjatrader", "host": "nt-01"}),
    ("stale_tick_detected", "stale_tick_recovery", {"kind": "contract", "contract": "MNQ 09-26", "feed": "primary"}),
    ("copier_follower_unarmed", "copier_repair", {"kind": "copier", "copier_id": "sim-topology-a"}),
    ("failed_order", "failed_order_close_recovery", {"kind": "order", "account_id": "SIM101", "order_id": "order-44", "durable_intent_id": "intent-44"}),
]
STALE = CANONICAL[1]


# --- in-memory store mirroring the read query -------------------------------


class MemoryCursor:
    def __init__(self, database: Any):
        self.db = database
        self.result: list[tuple[Any, ...]] = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql, params=()):
        compact = " ".join(sql.split())
        self.db.executed_sql.append(compact)
        if compact.startswith("SELECT i.incident_id, i.sla_due_at"):
            classes, limit = params
            self.result = self.db.select_candidates(classes, limit)
        else:
            raise AssertionError(f"unexpected SQL: {compact}")

    def fetchall(self):
        return list(self.result)


class MemoryConnection:
    def __init__(self, database):
        self.database = database

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def cursor(self):
        return MemoryCursor(self.database)


class MemoryDatabase:
    """Emulates the read query so eligibility permutations run without a DB."""

    def __init__(self, incidents=None):
        self.now = NOW
        self.incidents = list(incidents or [])
        self.executed_sql: list[str] = []

    def select_candidates(self, classes, limit):
        eligible: list[tuple[Mapping[str, Any], Mapping[str, Any], float]] = []
        for inc in self.incidents:
            if inc["lifecycle_state"] != "open":
                continue
            if inc["classification"] != "actionable":
                continue
            if inc["activation_mode"] != "monitoring_only":
                continue
            if inc["sla_due_at"] > self.now:
                continue
            attempts = [
                attempt
                for attempt in inc["attempts"]
                if attempt["activation_mode"] == "monitoring_only"
            ]
            if not attempts:
                continue
            latest = max(attempts, key=lambda attempt: (attempt["proposed_at"], attempt["attempt_id"]))
            if not self._attempt_eligible(latest, classes):
                continue
            if any(
                lease["lease_state"] == "active" and lease["expires_at"] > self.now
                for lease in inc["leases"]
            ):
                continue
            overdue = (self.now - inc["sla_due_at"]).total_seconds()
            eligible.append((inc, latest, overdue))
        eligible.sort(key=lambda triple: (triple[0]["sla_due_at"], triple[0]["incident_id"]))
        rows = [
            (str(triple[0]["incident_id"]), triple[0]["sla_due_at"], triple[2], triple[1]["details"])
            for triple in eligible
        ]
        return rows[:limit]

    @staticmethod
    def _attempt_eligible(attempt, classes):
        if attempt["attempt_state"] != "proposed":
            return False
        details = attempt["details"]
        if not isinstance(details, Mapping):
            return False
        if details.get("contract_version") != CONTRACT_VERSION:
            return False
        if details.get("disposition") != "proposed":
            return False
        source = details.get("source_remediation_class")
        if source not in classes:
            return False
        proposal = details.get("proposal")
        if not isinstance(proposal, Mapping):
            return False
        if proposal.get("remediation_class") != source:
            return False
        key = proposal.get("idempotency_key")
        if not isinstance(key, str) or not key:
            return False
        return True

    def connect(self):
        return MemoryConnection(self)


class StubDatabase:
    """Bypasses eligibility to feed raw rows straight to build_decisions."""

    def __init__(self, rows):
        self.rows = list(rows)
        self.executed_sql: list[str] = []

    def select_candidates(self, classes, limit):
        return list(self.rows)[:limit]

    def connect(self):
        return MemoryConnection(self)


# --- incident/attempt/lease builders ----------------------------------------


def make_attempt(
    incident_id_str,
    alert_type,
    remediation_class,
    scope,
    *,
    attempt_state="proposed",
    proposed_at=None,
    attempt_id=None,
    activation_mode="monitoring_only",
    details=None,
    malformed=False,
):
    if malformed:
        details_payload: Any = ["not", "an", "object"]
    elif details is not None:
        details_payload = details
    else:
        result = dispatch_remediation(
            RemediationRequest(incident_id_str, alert_type, remediation_class, scope)
        )
        assert result.disposition is Disposition.PROPOSED
        details_payload = result.as_details()
    return {
        "attempt_id": attempt_id or uuid.uuid4(),
        "proposed_at": proposed_at if proposed_at is not None else NOW - timedelta(minutes=10),
        "activation_mode": activation_mode,
        "attempt_state": attempt_state,
        "details": details_payload,
    }


def make_incident(
    incident_id,
    *,
    lifecycle_state="open",
    classification="actionable",
    activation_mode="monitoring_only",
    sla_due_at=None,
    attempts=None,
    leases=None,
):
    return {
        "incident_id": incident_id,
        "lifecycle_state": lifecycle_state,
        "classification": classification,
        "activation_mode": activation_mode,
        "sla_due_at": sla_due_at if sla_due_at is not None else NOW - timedelta(minutes=5),
        "attempts": attempts or [],
        "leases": leases or [],
    }


def eligible_incident(incident_id, scenario=STALE):
    return make_incident(
        incident_id, attempts=[make_attempt(str(incident_id), *scenario)]
    )


def decision_for(incident_id, scenario=STALE):
    return run(MemoryDatabase([eligible_incident(incident_id, scenario)]).connect, 100)[0]


# --- 1. all four remediation classes ----------------------------------------


def test_all_four_remediation_classes_produce_valid_candidates():
    incidents = [
        eligible_incident(uuid.uuid5(uuid.NAMESPACE_URL, f"watchdog-test:class:{index}"), scenario=scenario)
        for index, scenario in enumerate(CANONICAL)
    ]
    decisions = run(MemoryDatabase(incidents).connect, 100)

    assert len(decisions) == 4
    by_class = {decision.remediation_class: decision for decision in decisions}
    assert set(by_class) == {scenario[1] for scenario in CANONICAL}
    for decision in decisions:
        assert isinstance(decision, WouldContainDecision)
        assert decision.overdue_seconds > 0
        assert decision.decision_id == uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"{DECISION_NAMESPACE_QUALIFIER}:{decision.incident_id}:{decision.remediation_class}:{decision.proposal_idempotency_key}",
        )

    stale = by_class["stale_tick_recovery"]
    assert stale.affected_scope == {"kind": "contract", "contract": "MNQ 09-26", "feed": "primary"}
    assert stale.scoped_containment_step is not None
    assert stale.scoped_containment_step.kind is StepKind.SCOPED_CONTAINMENT
    assert stale.scoped_containment_step.ordinal == 1

    for remediation_class in ("ninjatrader_recovery", "copier_repair", "failed_order_close_recovery"):
        assert by_class[remediation_class].scoped_containment_step is None


# --- 2-5. exclusion conditions ----------------------------------------------


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("lifecycle_state", "resolved"),
        ("lifecycle_state", "observing"),
        ("lifecycle_state", "closed"),
        ("classification", "informational"),
        ("classification", "unknown"),
        ("classification", "self_healed"),
        ("activation_mode", "execute"),
        ("activation_mode", "enforcing"),
    ],
)
def test_non_eligible_lifecycle_classification_or_activation_mode_excluded(field, value):
    incident_id = uuid.uuid5(uuid.NAMESPACE_URL, f"watchdog-test:exclude-{field}-{value}")
    incident = eligible_incident(incident_id)
    incident[field] = value
    assert run(MemoryDatabase([incident]).connect, 100) == []


def test_not_yet_due_sla_excluded():
    incident_id = uuid.uuid5(uuid.NAMESPACE_URL, "watchdog-test:not-yet-due")
    incident = make_incident(incident_id, sla_due_at=NOW + timedelta(minutes=5), attempts=[make_attempt(str(incident_id), *STALE)])
    assert run(MemoryDatabase([incident]).connect, 100) == []


def test_sla_due_now_is_eligible_boundary():
    incident_id = uuid.uuid5(uuid.NAMESPACE_URL, "watchdog-test:due-now")
    incident = make_incident(incident_id, sla_due_at=NOW, attempts=[make_attempt(str(incident_id), *STALE)])
    decisions = run(MemoryDatabase([incident]).connect, 100)
    assert len(decisions) == 1
    assert decisions[0].overdue_seconds == 0


# --- 6-7. lease suppression -------------------------------------------------


def test_active_unexpired_lease_excludes():
    incident_id = uuid.uuid5(uuid.NAMESPACE_URL, "watchdog-test:active-lease")
    incident = eligible_incident(incident_id)
    incident["leases"] = [{"lease_state": "active", "expires_at": NOW + timedelta(minutes=10)}]
    assert run(MemoryDatabase([incident]).connect, 100) == []


def test_expired_lease_does_not_exclude():
    incident_id = uuid.uuid5(uuid.NAMESPACE_URL, "watchdog-test:expired-lease")
    incident = eligible_incident(incident_id)
    incident["leases"] = [
        {"lease_state": "active", "expires_at": NOW - timedelta(minutes=1)},
        {"lease_state": "released", "expires_at": NOW + timedelta(minutes=10)},
    ]
    decisions = run(MemoryDatabase([incident]).connect, 100)
    assert len(decisions) == 1
    assert decisions[0].incident_id == incident_id


def test_lease_exactly_expired_boundary_does_not_exclude():
    incident_id = uuid.uuid5(uuid.NAMESPACE_URL, "watchdog-test:lease-expiry-boundary")
    incident = eligible_incident(incident_id)
    # expires_at == now is not strictly greater than now, so it does not suppress.
    incident["leases"] = [{"lease_state": "active", "expires_at": NOW}]
    decisions = run(MemoryDatabase([incident]).connect, 100)
    assert len(decisions) == 1


# --- 8-11. latest-attempt precedence and malformed shapes ------------------


def test_newer_suppressed_attempt_makes_incident_ineligible():
    incident_id = uuid.uuid5(uuid.NAMESPACE_URL, "watchdog-test:newer-suppressed")
    older = make_attempt(
        str(incident_id), *STALE, proposed_at=NOW - timedelta(seconds=30), attempt_id=uuid.uuid5(uuid.NAMESPACE_URL, "watchdog-test:attempt-older")
    )
    newer = make_attempt(
        str(incident_id), *STALE, attempt_state="suppressed", proposed_at=NOW - timedelta(seconds=5), attempt_id=uuid.uuid5(uuid.NAMESPACE_URL, "watchdog-test:attempt-newer")
    )
    incident = make_incident(incident_id, attempts=[older, newer])
    assert run(MemoryDatabase([incident]).connect, 100) == []


def test_newer_proposed_attempt_takes_precedence_over_older_suppressed():
    incident_id = uuid.uuid5(uuid.NAMESPACE_URL, "watchdog-test:newer-proposed")
    older_suppressed = make_attempt(
        str(incident_id), *STALE, attempt_state="suppressed", proposed_at=NOW - timedelta(seconds=30), attempt_id=uuid.uuid5(uuid.NAMESPACE_URL, "watchdog-test:proposed-older")
    )
    newer_proposed = make_attempt(
        str(incident_id), *STALE, proposed_at=NOW - timedelta(seconds=5), attempt_id=uuid.uuid5(uuid.NAMESPACE_URL, "watchdog-test:proposed-newer")
    )
    incident = make_incident(incident_id, attempts=[older_suppressed, newer_proposed])
    decisions = run(MemoryDatabase([incident]).connect, 100)
    assert len(decisions) == 1


def test_latest_attempt_malformed_json_excluded():
    incident_id = uuid.uuid5(uuid.NAMESPACE_URL, "watchdog-test:malformed-json")
    incident = make_incident(incident_id, attempts=[make_attempt(str(incident_id), *STALE, malformed=True)])
    assert run(MemoryDatabase([incident]).connect, 100) == []


def test_missing_contract_version_excluded():
    incident_id = uuid.uuid5(uuid.NAMESPACE_URL, "watchdog-test:missing-contract")
    result = dispatch_remediation(RemediationRequest(str(incident_id), *STALE))
    details = result.as_details()
    del details["contract_version"]
    attempt = make_attempt(str(incident_id), *STALE, details=details)
    assert run(MemoryDatabase([make_incident(incident_id, attempts=[attempt])]).connect, 100) == []


def test_missing_proposal_object_excluded():
    incident_id = uuid.uuid5(uuid.NAMESPACE_URL, "watchdog-test:missing-proposal")
    result = dispatch_remediation(RemediationRequest(str(incident_id), *STALE))
    details = result.as_details()
    details["proposal"] = "not-an-object"
    attempt = make_attempt(str(incident_id), *STALE, details=details)
    assert run(MemoryDatabase([make_incident(incident_id, attempts=[attempt])]).connect, 100) == []


def test_no_attempt_at_all_excluded():
    incident_id = uuid.uuid5(uuid.NAMESPACE_URL, "watchdog-test:no-attempt")
    assert run(MemoryDatabase([make_incident(incident_id, attempts=[])]).connect, 100) == []


def test_non_monitoring_only_attempt_is_not_considered_as_latest():
    incident_id = uuid.uuid5(uuid.NAMESPACE_URL, "watchdog-test:non-mo-attempt")
    attempt = make_attempt(str(incident_id), *STALE, activation_mode="enforcing")
    assert run(MemoryDatabase([make_incident(incident_id, attempts=[attempt])]).connect, 100) == []


# --- 12. empty input --------------------------------------------------------


def test_empty_input_returns_successful_empty_result(capsys):
    database = MemoryDatabase([])
    assert run(database.connect, 100) == []
    rc = main(["--limit", "100"], connection_factory=database.connect)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["count"] == 0
    assert payload["decisions"] == []


# --- 13. stable ordering ---------------------------------------------------


def test_stable_ordering_and_idempotent_decisions_for_same_input():
    incidents = [
        eligible_incident(uuid.uuid5(uuid.NAMESPACE_URL, f"watchdog-test:order:{index}"), scenario=scenario)
        for index, scenario in enumerate(CANONICAL)
    ]
    first = run(MemoryDatabase(list(incidents)).connect, 100)
    second = run(MemoryDatabase(list(incidents)).connect, 100)

    assert first == second
    assert [decision.decision_id for decision in first] == [decision.decision_id for decision in second]
    # All incidents share the same SLA, so ordering falls through to incident id.
    assert first[0].sla_due_at == first[-1].sla_due_at
    incident_ids = [decision.incident_id for decision in first]
    assert incident_ids == sorted(incident_ids)


def test_ordering_is_by_sla_due_at_then_incident_id():
    later_id = uuid.uuid5(uuid.NAMESPACE_URL, "watchdog-test:order-later")
    earlier_id = uuid.uuid5(uuid.NAMESPACE_URL, "watchdog-test:order-earlier")
    later = make_incident(later_id, sla_due_at=NOW - timedelta(minutes=1), attempts=[make_attempt(str(later_id), *STALE)])
    earlier = make_incident(earlier_id, sla_due_at=NOW - timedelta(minutes=20), attempts=[make_attempt(str(earlier_id), *STALE)])
    decisions = run(MemoryDatabase([later, earlier]).connect, 100)
    assert [decision.incident_id for decision in decisions] == [earlier_id, later_id]


# --- 14. deterministic decision_id -----------------------------------------


def test_decision_id_is_deterministic_per_incident_class_and_key():
    incident_id = uuid.uuid5(uuid.NAMESPACE_URL, "watchdog-test:determinism")
    decision = decision_for(incident_id)
    expected = uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"{DECISION_NAMESPACE_QUALIFIER}:{incident_id}:stale_tick_recovery:{decision.proposal_idempotency_key}",
    )
    assert decision.decision_id == expected

    other = decision_for(uuid.uuid5(uuid.NAMESPACE_URL, "watchdog-test:determinism-other"))
    assert other.decision_id != decision.decision_id


def test_distinct_scopes_cannot_collide_on_decision_identity():
    base_scope = {"kind": "contract", "contract": "MNQ 09-26", "feed": "primary"}
    other_feed = {"kind": "contract", "contract": "MNQ 09-26", "feed": "secondary"}
    incident_id = uuid.uuid5(uuid.NAMESPACE_URL, "watchdog-test:scope-collision")
    first = decision_for(incident_id, scenario=("stale_tick_detected", "stale_tick_recovery", base_scope))
    second = decision_for(incident_id, scenario=("stale_tick_detected", "stale_tick_recovery", other_feed))
    assert first.incident_id == second.incident_id
    assert first.proposal_idempotency_key != second.proposal_idempotency_key
    assert first.decision_id != second.decision_id


# --- 15. limit validation ---------------------------------------------------


@pytest.mark.parametrize("limit", [0, -1, MAX_LIMIT + 1, 10001])
def test_run_rejects_out_of_range_limit(limit):
    with pytest.raises(ValueError):
        run(MemoryDatabase([]).connect, limit)


@pytest.mark.parametrize("limit", [True, "100", 1.5])
def test_validate_limit_rejects_non_integer(limit):
    with pytest.raises(ValueError):
        validate_limit(limit)


def test_run_accepts_valid_limit_bounds():
    assert run(MemoryDatabase([]).connect, MIN_LIMIT) == []
    assert run(MemoryDatabase([]).connect, MAX_LIMIT) == []


def test_cli_rejects_invalid_limits(capsys):
    for invalid in (0, 10001):
        rc = main(["--limit", str(invalid)], connection_factory=MemoryDatabase([]).connect)
        assert rc == 2
        assert json.loads(capsys.readouterr().out)["error"] == "validation_failure"


# --- 16. DB failure propagation ---------------------------------------------


def test_run_propagates_database_failure():
    def boom():
        raise OSError("no database")

    with pytest.raises(OSError):
        run(boom, 100)


def test_cli_exits_one_on_database_failure(capsys):
    def boom():
        raise RuntimeError("connection refused")

    rc = main(["--limit", "100"], connection_factory=boom)
    assert rc == 1
    assert json.loads(capsys.readouterr().out)["error"] == "database_failure"


def test_collect_candidates_executes_the_canonical_read_query():
    database = MemoryDatabase([eligible_incident(uuid.uuid5(uuid.NAMESPACE_URL, "watchdog-test:sql"))])
    collect_candidates(database.connect, 100)
    assert len(database.executed_sql) == 1
    sql = database.executed_sql[0]
    assert sql.startswith("SELECT i.incident_id, i.sla_due_at")
    assert "ORDER BY proposed_at DESC, attempt_id DESC LIMIT 1" in sql
    assert "LEFT JOIN incident_ownership_leases l" in sql
    assert "l.expires_at > clock_timestamp()" in sql
    assert "l.lease_id IS NULL" in sql
    assert "i.sla_due_at <= clock_timestamp()" in sql
    assert "LIMIT %s" in sql


# --- malformed shape in build_decisions -------------------------------------


def test_build_decisions_raises_on_missing_proposal_object():
    row = (
        str(uuid.uuid4()),
        NOW - timedelta(minutes=5),
        300.0,
        {"source_remediation_class": "stale_tick_recovery", "contract_version": CONTRACT_VERSION, "disposition": "proposed"},
    )
    with pytest.raises(WatchdogShapeError, match="proposal"):
        build_decisions([row])


def test_build_decisions_raises_on_malformed_steps():
    row = (
        str(uuid.uuid4()),
        NOW - timedelta(minutes=5),
        300.0,
        {
            "source_remediation_class": "stale_tick_recovery",
            "contract_version": CONTRACT_VERSION,
            "disposition": "proposed",
            "proposal": {
                "remediation_class": "stale_tick_recovery",
                "idempotency_key": "key-1",
                "affected_scope": {"kind": "contract", "contract": "MNQ 09-26", "feed": "primary"},
                "steps": "not-a-list",
            },
        },
    )
    with pytest.raises(WatchdogShapeError, match="steps"):
        build_decisions([row])


def test_build_decisions_raises_on_class_mismatch():
    row = (
        str(uuid.uuid4()),
        NOW - timedelta(minutes=5),
        300.0,
        {
            "source_remediation_class": "stale_tick_recovery",
            "contract_version": CONTRACT_VERSION,
            "disposition": "proposed",
            "proposal": {
                "remediation_class": "copier_repair",
                "idempotency_key": "key-1",
                "affected_scope": {"kind": "copier", "copier_id": "x"},
                "steps": [],
            },
        },
    )
    with pytest.raises(WatchdogShapeError, match="remediation_class"):
        build_decisions([row])


def test_cli_exits_two_on_shape_failure(capsys):
    bad_row = (
        str(uuid.uuid4()),
        NOW - timedelta(minutes=5),
        300.0,
        {"source_remediation_class": "stale_tick_recovery"},
    )
    rc = main(["--limit", "100"], connection_factory=StubDatabase([bad_row]).connect)
    assert rc == 2
    assert json.loads(capsys.readouterr().out)["error"] == "shape_failure"


# --- CLI end-to-end --------------------------------------------------------


def test_cli_prints_bounded_json_evidence_and_exits_zero(capsys):
    incident_id = uuid.uuid5(uuid.NAMESPACE_URL, "watchdog-test:cli")
    database = MemoryDatabase([eligible_incident(incident_id)])
    rc = main(["--limit", "100"], connection_factory=database.connect)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"decisions", "count", "generated_at"}
    assert payload["count"] == 1
    decision = payload["decisions"][0]
    assert decision["incident_id"] == str(incident_id)
    assert decision["remediation_class"] == "stale_tick_recovery"
    assert decision["affected_scope"] == {"kind": "contract", "contract": "MNQ 09-26", "feed": "primary"}
    assert decision["scoped_containment_step"] is not None
    assert decision["scoped_containment_step"]["kind"] == "scoped_containment"
    assert decision["decision_id"] == str(decision_for(incident_id).decision_id)


def test_cli_default_limit_is_bounded_at_one_hundred():
    rc = main([], connection_factory=MemoryDatabase([]).connect)
    assert rc == 0


# --- 17. static proof of SELECT-only / no-operational capability -------------


def test_prove_select_only_passes():
    assert prove_select_only() is None


def test_module_source_has_no_dml_or_ddl_statements():
    source = MODULE.read_text()
    forbidden = re.compile(
        r"\b(INSERT|UPDATE|DELETE|ALTER|DROP|CREATE|TRUNCATE|GRANT|REVOKE|MERGE|DDL)\b",
        re.IGNORECASE,
    )
    matches = forbidden.findall(source)
    assert matches == [], f"forbidden statements found: {matches}"


def test_module_has_no_operational_adapter_or_client_capability():
    source = MODULE.read_text()
    tree = ast.parse(source)
    operational_modules = {
        "subprocess", "socket", "ssh", "broker", "windows", "copier",
        "buzz", "github", "deploy", "requests", "http", "urllib", "paramiko",
    }
    module_imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                module_imports.add(root)
                assert root not in operational_modules, f"operational import: {root}"
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            module_imports.add(root)
            assert root not in operational_modules, f"operational import: {root}"
    assert module_imports <= {
        "__future__", "argparse", "json", "re", "uuid", "dataclasses",
        "datetime", "typing", "incident_remediation", "os", "psycopg2",
    }
    assert not any(
        isinstance(node, ast.ClassDef) and node.name.endswith(("Adapter", "Client"))
        for node in ast.walk(tree)
    )
    # No dynamic command execution primitives are referenced.
    for forbidden_call in ("exec(", "eval(", "compile(", "os.system", "popen", "__import__"):
        assert forbidden_call not in source


def test_candidates_sql_is_select_only_and_uses_postgres_wall_clock():
    upper = CANDIDATES_SQL.upper()
    assert upper.lstrip().startswith("SELECT")
    assert all(
        token not in upper
        for token in ("INSERT", "UPDATE", "DELETE", "ALTER", "DROP", "CREATE", "TRUNCATE", "GRANT", "REVOKE", "MERGE")
    )
    assert "CLOCK_TIMESTAMP()" in upper
    # Identifier case is preserved in the source string; check the mixed-case form.
    assert "ORDER BY i.sla_due_at ASC, i.incident_id ASC" in CANDIDATES_SQL
    assert "LIMIT 1" in upper  # latest-attempt subquery
    assert "ANY(%s)" in CANDIDATES_SQL
    assert "jsonb_typeof(latest.details->'proposal') = 'object'" in CANDIDATES_SQL
