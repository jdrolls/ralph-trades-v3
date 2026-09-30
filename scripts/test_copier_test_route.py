from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from pathlib import Path

import pytest

from copier_coverage_reconcile import CopierExclusion, ExclusionEvidence
import copier_test_route as route


NOW = datetime(2026, 9, 29, 13, 0, tzinfo=timezone.utc)


def facts(**changes):
    values = dict(
        master_id=22, master_name="SimRalph-test", master_broker_account_name="SimRalph-test",
        master_role="test", master_active=True,
        master_enabled_strategy_count=0, master_open_position_count=0,
        master_working_order_count=0, master_prop_account_count=0,
        follower_id=168, follower_role="bench", follower_active=True,
        follower_tradovate_account_id="0", strategy_count=2,
        enabled_strategy_count=0, position_history_count=0, open_position_count=0,
        working_order_count=0, historical_order_count=0,
        execution_count=0, prop_account_count=0,
        instrument_id="ES.v.0", instrument_symbol="ES", instrument_active=True,
    )
    values.update(changes)
    return route.ReservedTestFacts(**values)


def evidence(entries=(), **changes):
    values = dict(source="reviewed NT/DB evidence", entries=tuple(entries), declared=True, attested_at=NOW)
    values.update(changes)
    return ExclusionEvidence(**values)


def test_builder_proposes_only_reserved_route_and_uses_executor_contract(monkeypatch):
    seen = {}

    def resolve(instrument_id, *, ref_date):
        seen.update(instrument_id=instrument_id, ref_date=ref_date)
        return "ES 12-26"

    monkeypatch.setattr(route, "resolve_executor_contract", resolve)
    result = route._build_reserved_test_desired_state(facts(), evidence(), now=NOW)
    assert len(result.routes) == 1
    proposed = result.routes[0]
    assert (proposed.master, proposed.instrument_root, proposed.follower) == (
        "SimRalph-Test", "ES", "SimRalph-147"
    )
    assert proposed.live_strategy_id == "test-only:1617:SimRalph-test:ES:SimRalph-147"
    assert proposed.resolved_contract == "ES 12-26"
    assert proposed.live_strategy_id.startswith("test-only:")
    assert proposed.pfa_id.startswith("test-only:")
    assert seen == {"instrument_id": "ES.v.0", "ref_date": NOW}


@pytest.mark.parametrize("field", [
    "enabled_strategy_count", "open_position_count", "working_order_count",
    "position_history_count", "historical_order_count", "execution_count", "prop_account_count",
])
def test_builder_rejects_any_follower_allocation_or_history(monkeypatch, field):
    monkeypatch.setattr(route, "resolve_executor_contract", lambda *_args, **_kwargs: "ES 12-26")
    with pytest.raises(ValueError, match="allocated or has runtime history"):
        route._build_reserved_test_desired_state(facts(**{field: 1}), evidence(), now=NOW)


@pytest.mark.parametrize("field", [
    "master_enabled_strategy_count", "master_open_position_count",
    "master_working_order_count", "master_prop_account_count",
])
def test_builder_rejects_master_runtime_activity(monkeypatch, field):
    monkeypatch.setattr(route, "resolve_executor_contract", lambda *_args, **_kwargs: "ES 12-26")
    with pytest.raises(ValueError, match="master is allocated"):
        route._build_reserved_test_desired_state(facts(**{field: 1}), evidence(), now=NOW)


def test_builder_requires_reserved_master_id(monkeypatch):
    monkeypatch.setattr(route, "resolve_executor_contract", lambda *_args, **_kwargs: "ES 12-26")
    with pytest.raises(ValueError, match="database identity"):
        route._build_reserved_test_desired_state(facts(master_id=23), evidence(), now=NOW)


@pytest.mark.parametrize("field,value", [
    ("master_name", "simralph-test"),
    ("master_name", "SimRalph-Test"),
    ("master_broker_account_name", "SimRalph-Test"),
    ("master_broker_account_name", "SimRalph-test-alias"),
])
def test_builder_requires_exact_database_identity_before_native_mapping(monkeypatch, field, value):
    monkeypatch.setattr(route, "resolve_executor_contract", lambda *_args, **_kwargs: "ES 12-26")
    with pytest.raises(ValueError, match="master database identity changed"):
        route._build_reserved_test_desired_state(facts(**{field: value}), evidence(), now=NOW)


def test_builder_rejects_unrelated_or_stale_exclusion(monkeypatch):
    monkeypatch.setattr(route, "resolve_executor_contract", lambda *_args, **_kwargs: "ES 12-26")
    unrelated = CopierExclusion("other", "ES", "ES 12-26", "SimRalph-147", "review")
    with pytest.raises(ValueError, match="does not match"):
        route._build_reserved_test_desired_state(facts(), evidence((unrelated,)), now=NOW)
    stale = evidence(attested_at=NOW - timedelta(seconds=301))
    with pytest.raises(ValueError, match="stale"):
        route._build_reserved_test_desired_state(facts(), stale, now=NOW)


def test_builder_rejects_exclusion_for_another_instrument_root(monkeypatch):
    monkeypatch.setattr(route, "resolve_executor_contract", lambda *_args, **_kwargs: "ES 12-26")
    wrong_root = CopierExclusion("SimRalph-test", "NQ", "NQ 12-26", "SimRalph-147", "review")
    with pytest.raises(ValueError, match="mismatched instrument root"):
        route._build_reserved_test_desired_state(facts(), evidence((wrong_root,)), now=NOW)


def test_matching_exclusion_suppresses_route(monkeypatch):
    monkeypatch.setattr(route, "resolve_executor_contract", lambda *_args, **_kwargs: "ES 12-26")
    excluded = CopierExclusion("SimRalph-Test", "ES", "ES 12-26", "SimRalph-147", "held for review")
    result = route._build_reserved_test_desired_state(facts(), evidence((excluded,)), now=NOW)
    assert result.routes == ()
    assert result.exclusions == (excluded,)


def test_fetch_facts_sets_transaction_read_only_and_uses_one_row():
    class Result:
        def fetchall(self):
            return [SimpleNamespace(_mapping={
                "master_id": 22, "master_name": "SimRalph-test",
                "master_broker_account_name": "SimRalph-test",
                "master_role": "test", "master_active": True,
                "master_enabled_strategy_count": 0, "master_open_position_count": 0,
                "master_working_order_count": 0, "master_prop_account_count": 0,
                "follower_id": 168, "follower_role": "bench", "follower_active": True,
                "follower_tradovate_account_id": "0", "strategy_count": 2,
                "enabled_strategy_count": 0, "position_history_count": 0, "open_position_count": 0,
                "working_order_count": 0, "historical_order_count": 0,
                "execution_count": 0, "prop_account_count": 0,
                "instrument_id": "ES.v.0", "instrument_symbol": "ES", "instrument_active": True,
            })]

    class Session:
        def __init__(self):
            self.calls = []
        def execute(self, statement, params=None):
            self.calls.append((str(statement), params))
            return Result() if params is not None else Result()

    session = Session()
    result = route._fetch_facts(session)
    assert result.follower_id == 168
    assert session.calls[0][0] == "SET TRANSACTION READ ONLY"
    assert "SELECT" in session.calls[1][0]
    assert "master.broker_account_name AS master_broker_account_name" in session.calls[1][0]
    assert "count(lp.id) FILTER" in session.calls[1][0]
    assert "count(lo.id) AS historical_order_count" in session.calls[1][0]
    assert "NULLIF(lower(trim(follower.broker_account_name)), '')" in session.calls[1][0]
    assert "trim(follower.tradovate_account_id) <> '0'" in session.calls[1][0]
    assert session.calls[1][1] == {"master": "SimRalph-test", "follower": "SimRalph-147", "instrument_id": "ES.v.0"}


def test_tradovate_account_id_is_a_string_and_zero_is_the_only_unassigned_sentinel():
    assert route._required_text({"account": "0"}, "account") == "0"
    with pytest.raises(ValueError, match="nonempty string"):
        route._required_text({"account": 0}, "account")


def test_module_has_no_mutating_sql_or_production_loader_wiring():
    source = Path(route.__file__).read_text()
    assert "INSERT" not in source.upper()
    assert "UPDATE" not in source.upper()
    assert "DELETE" not in source.upper()
    assert "load_db_state" not in source
    assert "build_desired_state" not in source
