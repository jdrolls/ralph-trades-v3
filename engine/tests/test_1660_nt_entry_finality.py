"""Fixture-driven finality rules for #1660; all cases are DB/broker free."""
from __future__ import annotations

import ast
import importlib.util
import json
import logging
import os
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path


_PATH = Path(__file__).resolve().parents[2] / "services" / "nt-webhook" / "finality.py"
_spec = importlib.util.spec_from_file_location("_t1660_finality", _PATH)
finality = importlib.util.module_from_spec(_spec)
assert _spec and _spec.loader
sys.modules["_t1660_finality"] = finality
_spec.loader.exec_module(finality)

_RECONCILER_PATH = Path(__file__).resolve().parents[2] / "services" / "nt-webhook" / "reconciler.py"
_reconciler_spec = importlib.util.spec_from_file_location("_t1660_reconciler", _RECONCILER_PATH)
reconciler = importlib.util.module_from_spec(_reconciler_spec)
assert _reconciler_spec and _reconciler_spec.loader
sys.modules["_t1660_reconciler"] = reconciler
_reconciler_spec.loader.exec_module(reconciler)

# The webhook requires its Bearer secret at import time. These tests exercise
# only its pure insert-plan seam and never bind or send a request.
os.environ.setdefault("RALPH_NT_WEBHOOK_TOKEN", "test-token")
_SERVER_PATH = Path(__file__).resolve().parents[2] / "services" / "nt-webhook" / "server.py"
_server_spec = importlib.util.spec_from_file_location("_t1660_server", _SERVER_PATH)
server = importlib.util.module_from_spec(_server_spec)
assert _server_spec and _server_spec.loader
sys.modules["_t1660_server"] = server
_server_spec.loader.exec_module(server)

T0 = datetime(2026, 9, 1, 14, 30, tzinfo=timezone.utc)


def intent(**changes):
    values = dict(
        id="00000000-0000-0000-0000-000000000166", live_order_id=1660,
        account="SimCT-Tradeify-3", contract="M2K 09-26", action="Sell", quantity=1,
        created_at=T0, enabled_alert_seat=True,
    )
    values.update(changes)
    return finality.Intent(**values)


def evidence(kind="fill", **changes):
    values = dict(
        id="native-1", kind=kind, account="SimCT-Tradeify-3", contract="M2K SEP26",
        side="Short", quantity=1, occurred_at=T0 + timedelta(seconds=5),
    )
    values.update(changes)
    return finality.Evidence(**values)


def test_accepted_transport_is_not_input_to_fill_finality():
    # The pure finalizer has no transport argument at all: only native evidence
    # can yield Filled, while a normal native lag stays Sent/pending.
    outcome = finality.finality_for_intent(intent(), [], now=T0 + timedelta(seconds=10))
    assert outcome.state == "pending" and outcome.status is None


def test_resolved_contract_accepts_only_canonical_yyyy_mm_without_root_aliases():
    assert finality.resolved_contract("M2K 2026-09") == "M2K 2026-09"
    # Existing month-year representations retain their identical canonical form.
    assert finality.resolved_contract("M2K SEP26") == "M2K 2026-09"
    assert finality.resolved_contract("M2K 09-26") == "M2K 2026-09"
    # The new canonical form does not make near-miss spellings valid and never
    # translates a root (M2K and RTY remain separate contract identities).
    for malformed in ("M2K 2026/09", "M2K 2026-9", "M2K 2026-00", "M2K 2026-13", "M2K 202609"):
        assert finality.resolved_contract(malformed) is None
    assert finality.resolved_contract("RTY 2026-09") == "RTY 2026-09"
    assert finality.resolved_contract("RTY 2026-09") != finality.resolved_contract("M2K 2026-09")

    # The representation is accepted through the actual source-order match, not
    # merely as an isolated parser result.
    canonical_intent = intent(contract="M2K 2026-09", native_order_id="NT-1")
    assert finality.evidence_matches(canonical_intent, evidence(native_order_id="NT-1"))


def test_native_fill_and_normal_lag():
    linked = intent(native_order_id="NT-1")
    assert finality.finality_for_intent(linked, [evidence(native_order_id="NT-1")], now=T0).state == "filled"
    assert finality.finality_for_intent(linked, [], now=T0 + timedelta(seconds=299)).state == "pending"


def test_fingerprinted_intent_can_fill_from_unfingerprinted_native_execution_when_order_id_links():
    decision = "a" * 64
    outcome = finality.finality_for_intent(
        intent(decision_fingerprint=decision, native_order_id="NT-1"),
        [evidence(decision_fingerprint=None, native_order_id="NT-1")],
        now=T0,
    )
    assert outcome.state == "filled"
    assert outcome.filled_at == T0 + timedelta(seconds=5)


def test_tuple_only_native_fill_is_uncertain_not_source_order_finality():
    # #2113: before settlement expiry an unlinked tuple fill stays pending so the
    # fill reconciler/executor can book a healthy entry without a Sent ->
    # Uncertain mislabel; after expiry it is observable uncertainty.
    pending = finality.finality_for_intent(intent(), [evidence()], now=T0)
    assert (pending.state, pending.status) == ("pending", None)
    outcome = finality.finality_for_intent(intent(), [evidence()], now=T0 + timedelta(minutes=10))
    assert (outcome.state, outcome.status, outcome.reason) == (
        "uncertain", "Uncertain", "native_fill_missing_durable_correlation"
    )


def test_tuple_matching_rejection_with_mismatched_fingerprint_is_explicitly_ambiguous():
    decision = "a" * 64
    source = intent(decision_fingerprint=decision)
    mismatched = evidence(
        "rejection", side="SellShort", decision_fingerprint="b" * 64,
        reason="real native rejection",
    )
    assert finality._tuple_matches(source, mismatched)
    assert finality.durable_identity_mismatch_reason(source, mismatched) == "native_decision_fingerprint_mismatch"
    assert not finality.evidence_matches(source, mismatched)

    # A known conflicting source identity is not a missing link and must not be
    # silently excluded as Pending or ordinary correlation uncertainty.
    outcome = finality.finality_for_intent(source, [mismatched], now=T0)
    assert (outcome.state, outcome.status, outcome.reason, outcome.evidence_ids, outcome.alert) == (
        "ambiguous", "Uncertain", "native_decision_fingerprint_mismatch",
        (mismatched.id,), True,
    )


def test_historical_m2k_sellshort_rejection_without_a_durable_link_stays_uncertain():
    fixture = json.loads((Path(__file__).parent / "fixtures" / "nt_finality" /
                          "2026-09-01_m2k_market_data_rejection.json").read_text())
    # RalphFillsExporter posts OrderAction.ToString(): a short entry is SellShort,
    # not Sell. This historical producer-shaped event has no source correlation.
    rejection = evidence(
        kind="rejection", id=fixture["order_id"], side=fixture["order_action"],
        quantity=fixture["quantity"], contract=fixture["instrument"], reason=fixture["reason"],
        occurred_at=datetime.fromisoformat(fixture["timestamp"].replace("Z", "+00:00")),
    )
    assert finality.finality_for_intent(intent(), [rejection], now=T0).state == "pending"
    outcome = finality.finality_for_intent(intent(), [rejection], now=T0 + timedelta(minutes=10))
    assert (outcome.state, outcome.status, outcome.alert) == ("uncertain", "Uncertain", True)
    assert outcome.reason == "native_rejection_missing_durable_correlation"
    assert outcome.evidence_ids == (rejection.id,)


def test_correlated_sellshort_rejection_is_terminal_and_exit_actions_are_rejected():
    decision = "a" * 64
    rejection = evidence(
        "rejection", side="SellShort", decision_fingerprint=decision,
        reason="native rejected",
    )
    outcome = finality.finality_for_intent(intent(decision_fingerprint=decision), [rejection], now=T0)
    assert (outcome.state, outcome.status) == ("rejected", "Rejected")
    assert finality.action_from_native_order_action("Buy") == "Buy"
    assert finality.action_from_native_order_action("SellShort") == "Sell"
    assert finality.action_from_native_order_action("Sell") is None
    assert finality.action_from_native_order_action("BuyToCover") is None
    # #2113: NT reports a CrossTrade short ENTRY from flat as "Sell". The tuple
    # vocabulary map above stays entry-only (Sell is still exit vocabulary for
    # tuple correlation), but a Sell rejection carrying the exact NT order ID the
    # strict reconciler linker wrote onto the source intent is admitted.
    sell_rejection = evidence("rejection", side="Sell", native_order_id="NT-SELL-1", reason="no market data")
    assert not finality._tuple_matches(intent(), sell_rejection)
    assert not finality.evidence_matches(intent(native_order_id="NT-OTHER"), sell_rejection)
    linked = finality.finality_for_intent(intent(native_order_id="NT-SELL-1"), [sell_rejection], now=T0)
    assert (linked.state, linked.status) == ("rejected", "Rejected")
    assert not finality.evidence_matches(
        intent(native_order_id="NT-SELL-1"),
        evidence("rejection", side="BuyToCover", native_order_id="NT-SELL-1"),
    )


def test_fair_intent_batch_sql_projects_its_repair_lane_and_reserves_both_lanes():
    # New pending/partial work receives a fixed majority of every pass; historic
    # uncertain/ambiguous rows get a finite repair reservation. The derived-table
    # projection is load-bearing: PostgreSQL otherwise rejects ORDER BY a column
    # omitted from a UNION result.
    assert finality.FRESH_INTENT_BATCH_SIZE + finality.UNCERTAIN_REPAIR_BATCH_SIZE == finality.INTENT_BATCH_SIZE
    assert 0 < finality.UNCERTAIN_REPAIR_BATCH_SIZE < finality.INTENT_BATCH_SIZE
    sql = finality._INTENTS_SQL
    assert "FROM (\n      -- repair_lane" in sql
    assert sql.count("enabled_alert_seat, repair_lane") == 2
    assert "ORDER BY repair_lane ASC" in sql
    assert "CASE WHEN repair_lane = 0 THEN created_at END DESC" in sql
    assert "CASE WHEN repair_lane = 1 THEN created_at END ASC" in sql
    assert "LIMIT %s" in sql


def _order_update_payload(**changes):
    payload = {
        "order_id": "NT-M2K-20260901-0001",
        "account": "SimCT-Tradeify-3",
        "instrument": "M2K SEP26",
        "order_action": "SellShort",
        "order_state": "Rejected",
        "quantity": 1,
        "limit_price": None,
        "stop_price": None,
        "timestamp": "2026-09-01T14:31:02Z",
        "reason": "Market data is not enabled for M2K SEP26",
    }
    payload.update(changes)
    return payload


def test_order_update_code_before_migration_preserves_native_rejection_then_uses_additive_columns():
    payload = _order_update_payload(decision_fingerprint="a" * 64)

    # Deployment can restart the webhook before scripts are synchronized/applied.
    # The legacy shape persists the entire native receipt rather than trying an
    # absent indexed column or dropping the rejection.
    sql, params, migration_required = server.order_insert_plan(set(), payload, 1, None, None)
    assert sql == server.ORDER_INSERT_LEGACY_SQL
    assert migration_required is True
    assert len(params) == 13
    assert params[-1].adapted["reason"] == payload["reason"]
    assert params[-1].adapted["decision_fingerprint"] == "a" * 64

    # Once the additive migration is present, the same producer-shaped event
    # retains raw_json and writes both indexed finality fields.
    sql, params, migration_required = server.order_insert_plan(
        server.ORDER_FINALITY_COLUMNS, payload, 1, None, None,
    )
    assert sql == server.ORDER_INSERT_SQL
    assert migration_required is False
    assert len(params) == 15
    assert params[-3].adapted["reason"] == payload["reason"]
    assert params[-2:] == (payload["reason"], "a" * 64)


def test_issue2100_addon_native_reason_key_reaches_the_indexed_column():
    # Exact shape the issue2100 RalphFillsExporter emits for a blown Bulenox seat:
    # `native_reason` (NT's e.Comment — logged by NT as "Native error") plus `error_code` (e.Error enum name).
    payload = _order_update_payload(
        account="BX103090-09", order_name="Copied", order_type="Market",
        native_reason="Order  can be placed by\nadministrators only",
        error_code="OrderRejected",
    )
    payload.pop("reason")
    assert server.normalized_native_reason(payload) == "Order can be placed by administrators only"
    sql, params, _ = server.order_insert_plan(
        server.ORDER_FINALITY_COLUMNS, payload, 1, None, None,
    )
    assert sql == server.ORDER_INSERT_SQL
    assert params[-2] == "Order can be placed by administrators only"
    # error_code is retained in raw_json only; it is not mistaken for native text.
    assert params[-3].adapted["error_code"] == "OrderRejected"
    no_text = _order_update_payload(error_code="OrderRejected")
    no_text.pop("reason")
    assert server.normalized_native_reason(no_text) is None


def test_malformed_optional_correlation_is_retained_raw_but_not_trusted_for_finality():
    payload = _order_update_payload(decision_fingerprint="not-a-fingerprint")
    sql, params, migration_required = server.order_insert_plan(
        server.ORDER_FINALITY_COLUMNS, payload, 1, None, None,
    )
    assert sql == server.ORDER_INSERT_SQL
    assert migration_required is False
    assert params[-3].adapted["decision_fingerprint"] == "not-a-fingerprint"
    assert params[-1] is None

    # A mixed/partially applied schema is unsafe because it would conceal one
    # finality dimension; fail closed rather than choose an ambiguous insert.
    try:
        server.order_insert_plan({"native_reason"}, payload, 1, None, None)
    except RuntimeError as exc:
        assert "finality schema is incomplete" in str(exc)
    else:
        raise AssertionError("partial #1660 schema was accepted")


def test_finality_runbook_records_safe_deploy_order_and_historical_m2k_limit():
    doc = (Path(__file__).resolve().parents[2] / "docs" / "NT_ENTRY_FINALITY.md").read_text()
    assert "code-before-migration" in doc
    assert "finality_migration_required" in doc
    assert "native_rejection_missing_durable_correlation" in doc
    assert "native_decision_fingerprint_mismatch" in doc
    assert "It is **not** `Rejected`." in doc


def test_rejection_can_use_exact_native_order_id_and_surfaces_a_known_order_id_conflict():
    linked = intent(native_order_id="NT-123")
    exact = evidence("rejection", side="SellShort", native_order_id="NT-123", reason="rejected")
    assert finality.finality_for_intent(linked, [exact], now=T0).state == "rejected"
    mismatched = evidence("rejection", side="SellShort", native_order_id="NT-456")
    outcome = finality.finality_for_intent(linked, [mismatched], now=T0)
    assert (outcome.state, outcome.reason) == ("ambiguous", "native_order_id_mismatch")


def test_settlement_expiry_and_late_fill_wins_no_fill():
    aged = T0 + timedelta(seconds=finality.SETTLEMENT_SECONDS + finality.CLOCK_SKEW_SECONDS + 1)
    linked = intent(native_order_id="NT-1")
    assert finality.finality_for_intent(linked, [], now=aged).state == "uncertain"
    # Out-of-order receipt after the provisional timeout repairs uncertainty.
    assert finality.finality_for_intent(linked, [evidence(native_order_id="NT-1")], now=aged).state == "filled"


def test_replay_is_idempotent_and_partial_fills_are_explicit():
    one_of_two = intent(quantity=2, native_order_id="NT-1")
    partial = evidence(quantity=1, native_order_id="NT-1")
    outcome = finality.finality_for_intent(one_of_two, [partial], now=T0)
    assert (outcome.state, outcome.status) == ("partial", "PartiallyFilled")
    # The same native ID replay is not double counted by the DB unique event key;
    # callers must present deduplicated persisted evidence.
    assert finality.evidence_fingerprint(one_of_two, outcome) == finality.evidence_fingerprint(one_of_two, outcome)
    completed = finality.finality_for_intent(
        one_of_two, [partial, evidence(id="native-2", quantity=1, native_order_id="NT-1")], now=T0
    )
    assert completed.state == "filled"


def test_collision_and_partial_rejection_are_uncertain_not_guessed():
    first, second = intent(id="00000000-0000-0000-0000-000000000001", native_order_id="NT-1"), intent(
        id="00000000-0000-0000-0000-000000000002", native_order_id="NT-1")
    outcomes = finality.outcomes_for([first, second], [evidence(native_order_id="NT-1")], now=T0)
    assert {outcome.state for outcome in outcomes.values()} == {"ambiguous"}
    decision = "c" * 64
    partial_rejection = finality.finality_for_intent(
        intent(quantity=2, decision_fingerprint=decision, native_order_id="NT-1"),
        [
            evidence(quantity=1, native_order_id="NT-1"),
            evidence("rejection", id="r", quantity=2, side="SellShort", decision_fingerprint=decision, native_order_id="NT-1"),
        ],
        now=T0,
    )
    assert partial_rejection.state == "ambiguous"


def test_account_contract_side_quantity_and_clock_mismatches_fail_closed():
    checks = [
        evidence(account="other"), evidence(contract="RTY SEP26"), evidence(side="Long"),
        evidence(quantity=2), evidence(occurred_at=T0 + timedelta(seconds=999)),
        evidence("rejection", quantity=None), evidence("rejection", quantity=2),
    ]
    for candidate in checks:
        assert not finality.evidence_matches(intent(), candidate)


def test_rejection_replay_and_reason_collision_are_explicit():
    decision = "d" * 64
    rejection = evidence("rejection", id="r1", side="SellShort", reason=" reject one ", decision_fingerprint=decision)
    source = intent(decision_fingerprint=decision)
    assert finality.finality_for_intent(source, [rejection], now=T0).state == "rejected"
    collision = finality.finality_for_intent(
        source,
        [rejection, evidence("rejection", id="r2", side="SellShort", reason="reject two", decision_fingerprint=decision)],
        now=T0,
    )
    assert collision.state == "ambiguous"


class _EvidenceCursor:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def execute(self, sql, params):
        self.calls.append((sql, params))

    def fetchall(self):
        return self.responses.pop(0)


def test_candidate_reads_are_per_intent_bounded_and_overflow_is_explicit(monkeypatch):
    monkeypatch.setattr(finality, "EVIDENCE_CANDIDATE_LIMIT", 1)
    row = dict(id="one", account="SimCT-Tradeify-3", contract="M2K SEP26", side="Short",
               quantity=1, occurred_at=T0 + timedelta(seconds=1), reason=None,
               decision_fingerprint=None, native_order_id=None)
    cur = _EvidenceCursor([[row, {**row, "id": "two"}], []])
    candidates, overflow = finality._read_evidence_for_intent(cur, intent())
    assert overflow and len(candidates) == 1
    assert len(cur.calls) == 2
    assert all(call[1][-1] == 2 for call in cur.calls)
    assert all("LIMIT %s" in call[0] and "NOW()" not in call[0] for call in cur.calls)


def test_purge_uses_bounded_delete_locking_without_audit_table_update_privilege():
    cur = _EvidenceCursor([])
    finality._purge(cur)
    assert len(cur.calls) == 1
    sql, params = cur.calls[0]
    assert params == (
        finality.RETENTION_DAYS, finality.PURGE_BATCH_SIZE, finality.RETENTION_DAYS,
    )
    assert "WITH expired AS" in sql
    assert "ORDER BY id" in sql and "LIMIT %s" in sql
    assert "DELETE FROM execution_finality_events AS event" in sql
    assert "USING expired" in sql and "event.id = expired.id" in sql
    assert sql.count("event.created_at < NOW() - make_interval(days => %s)") == 1
    assert "FOR UPDATE" not in sql.upper()
    assert "SKIP LOCKED" not in sql.upper()


class _PersistCursor:
    def __init__(self, current):
        self.current = current
        self.calls = []
        self._fetches = [current]

    def execute(self, sql, params):
        self.calls.append((sql, params))
        if "UPDATE live_orders" in sql or "UPDATE execution_intents" in sql or "INSERT INTO execution_finality_events" in sql:
            self._fetches.append({"id": 1})

    def fetchone(self):
        return self._fetches.pop(0)


def test_persist_is_atomic_and_uses_native_fill_time():
    cur = _PersistCursor({"live_status": "Sent", "filled_at": None, "finality_state": "pending"})
    fill_time = T0 + timedelta(seconds=7)
    outcome = finality.Outcome("filled", "Filled", None, ("fill:one",), False, fill_time)
    assert finality._persist_outcome(cur, intent(), outcome)
    live_update = next(params for sql, params in cur.calls if "UPDATE live_orders" in sql)
    assert live_update[4] == fill_time
    assert any("FOR UPDATE OF lo, ei" in sql for sql, _ in cur.calls)
    savepoint_calls = [
        (sql, params) for sql, params in cur.calls
        if sql in {"SAVEPOINT finality_outcome", "RELEASE SAVEPOINT finality_outcome"}
    ]
    assert savepoint_calls == [
        ("SAVEPOINT finality_outcome", ()),
        ("RELEASE SAVEPOINT finality_outcome", ()),
    ]


def test_persist_preserves_existing_filled_at():
    cur = _PersistCursor({"live_status": "Filled", "filled_at": T0, "finality_state": "pending"})
    assert finality._persist_outcome(cur, intent(), finality.Outcome("filled", "Filled", None, filled_at=T0 + timedelta(seconds=7)))
    assert not any("UPDATE live_orders" in sql for sql, _ in cur.calls)


def test_persist_refuses_competing_or_ineligible_live_order():
    cur = _PersistCursor({"live_status": "Filled", "filled_at": T0, "finality_state": "filled"})
    rejected = finality.Outcome("rejected", "Rejected", "native rejection", ("rejection:r",), True)
    assert not finality._persist_outcome(cur, intent(), rejected)
    assert len(cur.calls) == 1

    cancelled = _PersistCursor({"live_status": "Cancelled", "filled_at": None, "finality_state": "pending"})
    assert not finality._persist_outcome(cancelled, intent(), finality.Outcome("filled", "Filled", None, filled_at=T0))
    assert len(cancelled.calls) == 1


def test_finalizer_has_no_order_transport_calls_and_alerts_are_isolated():
    tree = ast.parse(_PATH.read_text())
    call_names = {
        node.func.id if isinstance(node.func, ast.Name) else node.func.attr
        for node in ast.walk(tree) if isinstance(node, ast.Call)
        and (isinstance(node.func, ast.Name) or isinstance(node.func, ast.Attribute))
    }
    assert not call_names.intersection({"place_order", "cancel_order", "flatten_position", "send_webhook"})
    # Alert errors are deliberately isolated from finality persistence.
    original = finality.notify
    finality.notify = lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("notification unavailable"))
    try:
        finality._notify(finality.Outcome("uncertain", "Uncertain", "bounded", alert=True), intent())
    finally:
        finality.notify = original


def test_finality_observer_logs_schema_or_runtime_failure_without_propagating(monkeypatch, caplog):
    def unavailable_finalizer():
        raise RuntimeError("relation execution_finality_events does not exist")

    fake_finality = types.ModuleType("finality")
    fake_finality.reconcile_entry_finality = unavailable_finalizer
    monkeypatch.setitem(sys.modules, "finality", fake_finality)

    with caplog.at_level(logging.ERROR, logger="nt-reconciler"):
        assert reconciler.reconcile_entry_finality_observe() is None

    assert "entry_finality_reconcile_failed" in caplog.text
    assert "schema may be missing or incompatible" in caplog.text
    assert "established reconciliation was not interrupted" in caplog.text


def test_existing_reconciler_schedule_invokes_isolated_finalizer():
    reconciler_path = Path(__file__).resolve().parents[2] / "services" / "nt-webhook" / "reconciler.py"
    tree = ast.parse(reconciler_path.read_text())
    main_guards = [
        node for node in tree.body if isinstance(node, ast.If)
        and isinstance(node.test, ast.Compare)
        and any(isinstance(item, ast.Constant) and item.value == "__main__" for item in ast.walk(node.test))
    ]
    assert len(main_guards) == 1
    calls = {
        node.func.id for node in ast.walk(main_guards[0])
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert {"reconcile_once", "reconcile_entry_finality_observe"}.issubset(calls)
    observer = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                    and node.name == "reconcile_entry_finality_observe")
    assert any(isinstance(node, ast.ExceptHandler) for node in ast.walk(observer))
