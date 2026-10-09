"""#1901 GAP-1: the seat's FIRST persisted contract is the reference.

* DB: ``scripts/migrate_2026-10-09_1901_frozen_winner_reference.sql`` makes the
  execution-relevant winners columns immutable once any live_strategies row
  references the winner (``RALPH_TEST_PG=docker``).
* Audit: ``post_market_audit`` re-runs the reference with the first contract's
  parameters and reports ``frozen_contract_drift`` instead of silently picking.
* Executor recorder: logs ``frozen_contract_executable_drift`` (no gating).
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.live import execution_contract as ec

ROOT = Path(__file__).resolve().parents[2]
FROZEN_MIGRATION = ROOT / "scripts" / "migrate_2026-10-09_1901_frozen_winner_reference.sql"
CONTRACTS_MIGRATION = ROOT / "scripts" / "migrate_2026-10-09_1901_execution_contracts.sql"
WINNER_ID = "22222222-2222-2222-2222-222222222222"
FREE_WINNER_ID = "33333333-3333-3333-3333-333333333333"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def pma():
    return _load("post_market_audit_1901_frozen", ROOT / "scripts" / "post_market_audit.py")


@pytest.fixture(scope="module")
def base_tests():
    return _load("t1901_contract_base", Path(__file__).with_name("test_1901_execution_contract.py"))


def _strat(sid=77, params='{"sl_ticks": 24, "tp_ticks": 48}', stype="orb", instr="ES.v.0",
           winner=WINNER_ID):
    # load_live_data row shape: [0]=id [1]=type [2]=instrument [3]=params text ...
    # [13]=winner_id [14]=run_id [15]=sim_account_id
    return (sid, stype, instr, params, "SimRalph-77", 1.0, None, None, None, None,
            "Mon,Tue,Wed,Thu,Fri", "live", 1, uuid.UUID(winner), None, 5)


def _first(params=None, *, winner=WINNER_ID, stype="orb", instr="ES.v.0", cid=9):
    return {"id": cid, "executable_hash": "sha256:" + "e" * 64, "recorded_at": "2026-10-09",
            "contract": {"executable": {
                "strategy": {"winner_id": winner, "strategy_type_id": stype,
                             "parameters": params if params is not None
                             else {"sl_ticks": 24, "tp_ticks": 48}},
                "instrument": {"winner_instrument_id": instr}}}}


# ---------------------------------------------------------------------------
# Audit reference resolution (pure; runs in CI without a DB)
# ---------------------------------------------------------------------------


def test_no_contract_falls_back_to_current_winner_with_label(pma):
    strats, info = pma.resolve_frozen_reference([_strat()], {})
    assert strats == [_strat()]
    assert info[77] == {"reference_source": "current_winner (no frozen contract)", "drift": None}


def test_matching_contract_is_reference_and_number_representation_is_not_drift(pma):
    first = _first({"sl_ticks": 24, "tp_ticks": 48})
    strats, info = pma.resolve_frozen_reference(
        [_strat(params='{"sl_ticks": 24.0, "tp_ticks": 48}')], {77: first})
    assert info[77]["reference_source"] == "first_contract"
    assert info[77]["drift"] is None
    assert info[77]["first_contract_id"] == 9


def test_parameter_drift_uses_first_contract_params_and_reports_every_key(pma):
    first = _first({"sl_ticks": 24, "tp_ticks": 48, "lookback": 5})
    current = '{"sl_ticks": 30, "tp_ticks": 48, "new_knob": 1}'
    strats, info = pma.resolve_frozen_reference([_strat(params=current)], {77: first})
    assert json.loads(strats[0][3]) == {"sl_ticks": 24, "tp_ticks": 48, "lookback": 5}
    # every other column of the row is untouched
    assert strats[0][:3] == _strat()[:3] and strats[0][4:] == _strat()[4:]
    assert info[77]["reference_source"] == "first_contract"
    drift = info[77]["drift"]
    assert drift["kind"] == "parameters"
    assert {c["key"]: (c["first"], c["current"]) for c in drift["changes"]} == {
        "lookback": (5, "<missing>"), "new_knob": ("<missing>", 1), "sl_ticks": (24, 30)}


@pytest.mark.parametrize("field,kwargs", [
    ("winner_id", {"winner": FREE_WINNER_ID}),
    ("strategy_type_id", {"stype": "vwap"}),
    ("instrument_id", {"instr": "NQ.v.0"}),
])
def test_identity_drift_is_reported_and_never_mixed(pma, field, kwargs):
    first = _first({"sl_ticks": 1}, **kwargs)
    strats, info = pma.resolve_frozen_reference([_strat()], {77: first})
    assert strats == [_strat()]  # no half-frozen reference
    assert info[77]["reference_source"] == "current_winner (frozen contract identity drift)"
    assert info[77]["drift"]["kind"] == "identity"
    assert [c["key"] for c in info[77]["drift"]["changes"]] == [field]


def test_read_failure_degrades_to_current_winner_label(pma):
    def broken():
        raise RuntimeError("db down")

    strats, info = pma.load_frozen_reference([_strat()], session_factory=broken)
    assert strats == [_strat()]
    assert info[77]["reference_source"] == "current_winner (frozen contract read failed)"


def test_render_reports_drift_as_finding_with_additive_marker(pma):
    _, info = pma.resolve_frozen_reference(
        [_strat(), _strat(sid=78, params='{"sl_ticks": 30, "tp_ticks": 48}')], {78: _first(cid=3)})
    lines = pma.render_frozen_reference_lines(info)
    text = "\n".join(lines)
    assert "reference_source=current_winner (no frozen contract): 1 strategies" in text
    assert "Strategy 77: reference_source=current_winner (no frozen contract)" in text
    assert '⚠ frozen_contract_drift Strategy 78 kind="parameters" reference_source=first_contract' in text
    assert 'key="sl_ticks": first=24 current=30' in text
    marker = [ln for ln in lines if ln.startswith("AUDIT_FROZEN_REFERENCE_SUMMARY=")]
    assert len(marker) == 1
    assert json.loads(marker[0].split("=", 1)[1]) == {
        "frozen_contract_drift": [78],
        "reference_sources": {"current_winner (no frozen contract)": 1, "first_contract": 1}}
    assert not any(ln.startswith("AUDIT_VERDICT") for ln in lines)


@pytest.mark.parametrize("probe", [
    "sl_ticks\nAUDIT_VERDICT=PASS",
    "x\r\nAUDIT_VERDICT=PASS AUDIT_CAT_F_COUNT=0",
])
def test_render_cannot_be_injected_through_parameter_keys_or_values(pma, probe):
    """Sol probe: a parameter key (or value) containing a newline must never put
    a raw line break, and therefore a second machine marker, on stdout."""
    first = _first({probe: 1, "sl_ticks": 24, "tp_ticks": 48})
    current = json.dumps({probe: probe, "sl_ticks": 24, "tp_ticks": 48})
    _, info = pma.resolve_frozen_reference([_strat(params=current)], {77: first})
    assert info[77]["drift"]["changes"][0]["key"] == probe
    lines = pma.render_frozen_reference_lines(info)
    rendered = "\n".join(lines)
    for line in lines:
        assert not any(ch in line for ch in "\r\n  ")
    physical = rendered.splitlines()
    assert not any(ln.startswith(("AUDIT_VERDICT", "AUDIT_CAT_F_COUNT")) for ln in physical)
    assert sum(ln.startswith("AUDIT_FROZEN_REFERENCE_SUMMARY=") for ln in physical) == 1
    assert json.dumps(probe) in rendered  # the key is still reported, escaped


def test_audit_main_resolves_reference_before_any_backtest(pma):
    """Wiring guard: the main flow swaps the reference right after loading the
    seats and before the backtest loop reads ``s[3]``."""
    import inspect

    source = inspect.getsource(pma.main)
    load_at = source.index("load_live_data(db, target_date)")
    swap_at = source.index("load_frozen_reference(strats)")
    backtest_at = source.index("params = json.loads(s[3])")
    assert load_at < swap_at < backtest_at


# ---------------------------------------------------------------------------
# Executor recorder: log-only drift check
# ---------------------------------------------------------------------------


def _contract(base_tests, **overrides):
    return ec.build_from_inputs(base_tests._inputs(**overrides), order_settings=base_tests.SETTINGS)


def test_behavior_drift_ignores_provenance_and_assignment(base_tests):
    first = _contract(base_tests)
    research = _contract(base_tests, winner__best_session="ASIA",
                         winner__session_selected_window="ASIA", winner__refined_run_id="x",
                         live_strategy__role="bench", live_strategy__broker_account_name="Other")
    assert ec.diff_contracts(first, research)["executable"]  # whole-section diff sees it
    assert ec.executable_behavior_drift(first, research) == []
    sized = _contract(base_tests, live_strategy__contract_size=2.0)
    assert {d["path"] for d in ec.executable_behavior_drift(first, sized)} >= {
        "sizing.declared_contract_size", "sizing.resolved_quantity"}
    params = _contract(base_tests, winner__parameters={"sl_ticks": 30, "tp_ticks": 48, "lookback": 5})
    paths = {d["path"] for d in ec.executable_behavior_drift(first, params)}
    assert "strategy.parameters.sl_ticks" in paths and "orders.bracket.sl_ticks" in paths


def test_classify_permitted_provenance_change_is_provenance_only(base_tests):
    first = _contract(base_tests)
    for overrides in ({"winner__best_session": "ASIA"},
                      {"winner__session_selected_window": "ASIA"},
                      {"winner__refined_run_id": "33333333-3333-3333-3333-333333333333"},
                      {"winner__best_session": "ASIA", "winner__session_selected_window": "ASIA",
                       "winner__refined_run_id": "33333333-3333-3333-3333-333333333333"}):
        diff = ec.diff_contracts(first, _contract(base_tests, **overrides))
        assert diff["executable"], overrides
        assert ec.classify_drift(diff) == "provenance_only_drift", overrides


@pytest.mark.parametrize("overrides", [
    {"winner__parameters": {"sl_ticks": 30, "tp_ticks": 48, "lookback": 5}},
    {"winner__best_session": "ASIA", "winner__parameters": {"sl_ticks": 30, "tp_ticks": 48}},
    {"winner__best_session": "ASIA", "live_strategy__contract_size": 2.0},
    {"winner__refined_run_id": "33333333-3333-3333-3333-333333333333", "winner__run_id": None},
    {"winner__rule_version": "r2"},
])
def test_classify_any_other_executable_change_is_still_executable_drift(base_tests, overrides):
    diff = ec.diff_contracts(_contract(base_tests), _contract(base_tests, **overrides))
    assert ec.classify_drift(diff) == "executable_drift"


def test_classify_schema_change_beats_provenance(base_tests):
    first = _contract(base_tests)
    later = dict(_contract(base_tests, winner__best_session="ASIA"), schema="live-execution-contract/v2")
    assert ec.classify_drift(ec.diff_contracts(first, later)) == "executable_drift"


def test_report_exits_zero_for_provenance_only_drift():
    report = _load("t1901_contract_report", ROOT / "scripts" / "execution_contract_report.py")
    assert report.exit_code([{"status": "provenance_only_drift"}]) == 0
    assert report.exit_code([{"status": "provenance_only_drift"},
                             {"status": "executable_drift"}]) == 1


def test_warn_logs_once_per_seat_and_hash(base_tests, caplog):
    ec._drift_warned.clear()
    first = {"id": 1, "executable_hash": "h", "contract": _contract(base_tests)}
    loaded = _contract(base_tests, winner__parameters={"sl_ticks": 30, "tp_ticks": 48, "lookback": 5})
    with caplog.at_level(logging.WARNING, logger=ec.log.name):
        assert ec.warn_frozen_contract_drift({77: first}, [(77, loaded)]) == 1
        assert ec.warn_frozen_contract_drift({77: first}, [(77, loaded)]) == 0
        assert ec.warn_frozen_contract_drift({77: first}, [(77, first["contract"])]) == 0
        assert ec.warn_frozen_contract_drift({}, [(77, loaded)]) == 0
    hits = [r for r in caplog.records if "frozen_contract_executable_drift" in r.getMessage()]
    assert len(hits) == 1 and "strategy.parameters.sl_ticks" in hits[0].getMessage()


def test_warn_never_raises(caplog):
    with caplog.at_level(logging.WARNING, logger=ec.log.name):
        assert ec.warn_frozen_contract_drift({77: {"contract": {}}}, [(77,)]) == 0
    assert any("frozen_contract_drift_check_failed" in r.getMessage() for r in caplog.records)


def test_isolated_first_contract_read_never_raises():
    class Broken:
        @contextmanager
        def begin_nested(self):
            yield

        def execute(self, *_a, **_k):
            raise RuntimeError("boom")

    assert ec._read_first_contracts_isolated(Broken(), [77]) == {}


# ---------------------------------------------------------------------------
# PostgreSQL (RALPH_TEST_PG=docker)
# ---------------------------------------------------------------------------


def _body(path: Path) -> str:
    return "\n".join(
        line for line in path.read_text().splitlines()
        if not line.startswith("\\set") and not line.startswith("SET search_path")
        and line.strip() not in {"BEGIN;", "COMMIT;"})


@pytest.fixture
def pg(base_tests):
    if os.environ.get("RALPH_TEST_PG") != "docker":
        pytest.skip("set RALPH_TEST_PG=docker for isolated PostgreSQL coverage")
    import psycopg2
    from sqlalchemy import create_engine

    schema = "t1901f_" + uuid.uuid4().hex
    env = os.environ
    conn = psycopg2.connect(dbname=env["POSTGRES_DB"], user=env["POSTGRES_USER"],
                            password=env["POSTGRES_PASSWORD"], host=env["POSTGRES_HOST"],
                            port=int(env["POSTGRES_PORT"]))
    conn.autocommit = True
    engine = create_engine(
        f"postgresql+psycopg2://{env['POSTGRES_USER']}:{env['POSTGRES_PASSWORD']}@"
        f"{env['POSTGRES_HOST']}:{env['POSTGRES_PORT']}/{env['POSTGRES_DB']}",
        connect_args={"options": f"-csearch_path={schema}"})
    try:
        with conn.cursor() as cur:
            cur.execute(f'CREATE SCHEMA "{schema}"')
            cur.execute(f'SET search_path TO "{schema}"')
            cur.execute(base_tests._FIXTURE_DDL)
            cur.execute("ALTER TABLE winners ADD COLUMN fresh_score real, "
                        "ADD COLUMN edge_status text, ADD COLUMN live_enabled boolean")
            cur.execute(
                "INSERT INTO winners (id, name, strategy_type_id, instrument_id, parameters, "
                "base_timeframe) VALUES (%s, 'free', 'orb', 'ES.v.0', '{\"sl_ticks\": 8}', '1m')",
                (FREE_WINNER_ID,))
            cur.execute(_body(CONTRACTS_MIGRATION))
            cur.execute(_body(FROZEN_MIGRATION))
        yield conn, engine
    finally:
        engine.dispose()
        with conn.cursor() as cur:
            cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        conn.close()


FROZEN_UPDATES = [
    "parameters = '{\"sl_ticks\": 30, \"tp_ticks\": 48}'",
    "strategy_type_id = 'vwap'",
    "instrument_id = 'NQ.v.0'",
    "base_timeframe = '15m'",
    "required_timeframes = '{15m}'",
    "contract_size = 2",
    "run_id = NULL",
    "rule_version = 'r2'",
    "name = 'renamed'",
]


@pytest.mark.parametrize("assignment", FROZEN_UPDATES)
def test_pg_frozen_column_change_on_referenced_winner_is_rejected(pg, assignment):
    import psycopg2

    conn, _ = pg
    with conn.cursor() as cur:
        with pytest.raises(psycopg2.errors.CheckViolation, match="#1901 winner .* frozen column"):
            cur.execute(f"UPDATE winners SET {assignment} WHERE id = %s", (WINNER_ID,))
        cur.execute("SELECT parameters, strategy_type_id, name FROM winners WHERE id = %s", (WINNER_ID,))
        assert cur.fetchone() == ({"sl_ticks": 24, "tp_ticks": 48}, "orb", "orb ES")


def test_pg_disabled_seat_still_freezes_its_winner(pg):
    import psycopg2

    conn, _ = pg
    with conn.cursor() as cur:
        cur.execute("UPDATE live_strategies SET is_enabled = FALSE")
        with pytest.raises(psycopg2.errors.CheckViolation):
            cur.execute("UPDATE winners SET parameters = '{}' WHERE id = %s", (WINNER_ID,))


def test_pg_unreferenced_winner_and_non_execution_columns_are_writable(pg):
    conn, _ = pg
    with conn.cursor() as cur:
        cur.execute("UPDATE winners SET parameters = '{\"sl_ticks\": 9}', base_timeframe = '5m' "
                    "WHERE id = %s", (FREE_WINNER_ID,))
        assert cur.rowcount == 1
        # Score refresh / edge / session-grid / refinement writers on a LIVE winner.
        cur.execute("UPDATE winners SET fresh_score = 1.5, edge_status = 'validated', "
                    "live_enabled = TRUE, best_session = 'ASIA', session_selected_window = 'ASIA', "
                    "refined_run_id = '11111111-1111-1111-1111-111111111111', "
                    "edge_fill_model = 'x', metrics_entry_model = 'calendar_day' WHERE id = %s",
                    (WINNER_ID,))
        assert cur.rowcount == 1
        # A no-op rewrite of a frozen column (same value) is allowed.
        cur.execute("UPDATE winners SET parameters = parameters, name = name WHERE id = %s", (WINNER_ID,))
        assert cur.rowcount == 1
        # Re-applying the migration is idempotent.
        cur.execute(_body(FROZEN_MIGRATION))
        cur.execute("SELECT count(*) FROM pg_trigger WHERE tgname = 'winners_frozen_live_reference'")
        assert cur.fetchone()[0] == 1


def test_pg_new_assignment_freezes_a_previously_free_winner(pg):
    import psycopg2

    conn, _ = pg
    with conn.cursor() as cur:
        cur.execute("INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled) "
                    "VALUES (78, %s, 5, TRUE)", (FREE_WINNER_ID,))
        with pytest.raises(psycopg2.errors.CheckViolation):
            cur.execute("UPDATE winners SET parameters = '{\"sl_ticks\": 9}' WHERE id = %s",
                        (FREE_WINNER_ID,))


def test_pg_recorder_logs_drift_against_first_contract(pg, base_tests, caplog):
    conn, engine = pg
    factory = base_tests._factory(engine)
    settings = base_tests.SETTINGS
    ec._drift_warned.clear()
    with factory() as db:
        first_views = [ec.view_from_inputs(i, order_settings=settings)
                       for i in ec.load_contract_inputs(db, [77])]
    with caplog.at_level(logging.WARNING, logger=ec.log.name):
        assert ec.record_contracts_sync(first_views, session_factory=factory) == 1
        # Seat-config change (not a winner edit — that is now impossible).
        with conn.cursor() as cur:
            cur.execute("UPDATE live_strategies SET contract_size = 2 WHERE id = 77")
        with factory() as db:
            later = [ec.view_from_inputs(i, order_settings=settings)
                     for i in ec.load_contract_inputs(db, [77])]
        assert ec.record_contracts_sync(later, session_factory=factory) == 1
    hits = [r for r in caplog.records if "frozen_contract_executable_drift" in r.getMessage()]
    assert len(hits) == 1
    assert "sizing.declared_contract_size" in hits[0].getMessage()
    assert not [r for r in caplog.records if "record_failed" in r.getMessage()]
    with factory() as db:
        firsts = ec.load_first_contracts(db, [77, 999])
    assert set(firsts) == {77}
    assert firsts[77]["contract"]["executable"]["sizing"]["declared_contract_size"] == 0.5


def test_pg_refresh_does_not_replace_frozen_strategy(pg, base_tests, pma):
    """End to end: first contract recorded at load -> a refresh that tries to
    rewrite the live winner's params is rejected -> score-only refresh succeeds
    -> the audit's reference for the seat is still the first contract."""
    import psycopg2
    from sqlalchemy.orm import Session

    conn, engine = pg
    factory = base_tests._factory(engine)
    with factory() as db:
        views = [ec.view_from_inputs(i, order_settings=base_tests.SETTINGS)
                 for i in ec.load_contract_inputs(db, [77])]
    assert ec.record_contracts_sync(views, session_factory=factory) == 1
    with conn.cursor() as cur:
        with pytest.raises(psycopg2.errors.CheckViolation):
            cur.execute("UPDATE winners SET parameters = '{\"sl_ticks\": 40, \"tp_ticks\": 80}', "
                        "fresh_score = 9 WHERE id = %s", (WINNER_ID,))
        cur.execute("UPDATE winners SET fresh_score = 9 WHERE id = %s", (WINNER_ID,))
        cur.execute("SELECT parameters, fresh_score FROM winners WHERE id = %s", (WINNER_ID,))
        assert cur.fetchone() == ({"sl_ticks": 24, "tp_ticks": 48}, 9.0)
    seat = _strat(params='{"sl_ticks": 24, "tp_ticks": 48}')
    strats, info = pma.load_frozen_reference([seat], session_factory=lambda: Session(engine))
    assert info[77]["reference_source"] == "first_contract" and info[77]["drift"] is None
    assert json.loads(strats[0][3]) == {"sl_ticks": 24, "tp_ticks": 48}
