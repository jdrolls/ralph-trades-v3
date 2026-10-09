"""#1901 part C: persisted frozen execution contract per live seat.

Covers the pure builder (determinism, executable-vs-cost separation), the drift
comparison, the best-effort executor writer (never raises, never blocks), the
executor hook, and — with ``RALPH_TEST_PG=docker`` — the migration (append-only,
idempotent) plus the real loader/writer/compare SQL.
"""
from __future__ import annotations

import asyncio
import copy
import importlib.util
import inspect
import json
import os
import re
import threading
import uuid
from contextlib import contextmanager
from datetime import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.live import execution_contract as ec

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "scripts" / "migrate_2026-10-09_1901_execution_contracts.sql"
SNAPSHOT = ROOT / "scripts" / "__tests__" / "fixtures" / "dora_schema_snapshot.txt"

RUN_ID = "11111111-1111-1111-1111-111111111111"
WINNER_ID = "22222222-2222-2222-2222-222222222222"


def _inputs(**overrides):
    inputs = {
        "live_strategy": {
            "id": 77, "winner_id": WINNER_ID, "sim_account_id": 5, "role": "live",
            "contract_size": Decimal("1.0"), "max_positions": 1,
            "daily_loss_limit": Decimal("1000000000"), "max_drawdown": None,
            "session_start": time(9, 30), "session_end": time(16, 0),
            "trading_days": "Mon,Tue,Wed,Thu,Fri", "entry_timing_mode": "signal_close",
            "executor_revision": "stable", "archetype_key": "ES|standard|stop_breakout|mid",
            "broker_account_name": "SimRalph-77",
            # Volatile state that must never move a hash.
            "is_enabled": True, "current_position": 0, "daily_pnl": Decimal("-250"),
            "execution_status": "execution_verified",
        },
        "winner": {
            "id": WINNER_ID, "name": "orb ES", "strategy_type_id": "orb",
            "instrument_id": "ES.v.0",
            "parameters": {"sl_ticks": 24, "tp_ticks": 48.0, "lookback": 5},
            "run_id": RUN_ID, "refined_run_id": None, "base_timeframe": "5m",
            "required_timeframes": ["5m"], "best_session": "RTH",
            "session_selected_window": "RTH", "contract_size": 1.0,
            "rule_version": "r1", "edge_fill_model": "explicit-baseline-fill/v3",
            "edge_gate_version": "edge/v7", "metric_version": "m3",
            "metrics_entry_model": "next_bar_open",
        },
        "instrument": {
            "id": "ES.v.0", "point_value": 50.0, "tick_value": 12.5, "fee": 4.0,
            "slippage_ticks": 1, "slippage_pessimistic_ticks": 2,
        },
        "mini_instrument": None,
        "run": {
            "id": RUN_ID, "code_revision": "abc123", "dataset_hash": "ds1",
            "engine_version": "e1", "calendar_version": "cme-calendar-v1",
            "fill_model_version": "explicit-baseline-fill/v3",
            "source_contract_policy": "front", "execution_contract": {
                "identity_hash": "f" * 64, "cost": {"version": "round-trip-cost/v2"},
                "fill": {"version": "explicit-baseline-fill/v3"},
            },
        },
        "archetype": {
            "archetype_key": "ES|standard|stop_breakout|mid",
            "execution_fingerprint": "sha256:" + "a" * 64,
            "key_schema_version": "archetype-key/v1",
            "fingerprint_schema_version": "execution-fingerprint/v1",
        },
        "has_followers": False,
        "configuration_fingerprint": "sha256:" + "c" * 64,
    }
    for dotted, value in overrides.items():
        target = inputs
        *path, leaf = dotted.split("__")
        for key in path:
            target = target[key]
        target[leaf] = value
    return inputs


SETTINGS = {
    "ralph_crosstrade_order_format": "atomic",
    "ralph_crosstrade_limit_format_seats": "",
    "ralph_crosstrade_limit_buffer_ticks": 4,
}


def _build(inputs=None, **kw):
    return ec.build_from_inputs(inputs or _inputs(), broker="crosstrade",
                                order_settings=kw.pop("order_settings", SETTINGS), **kw)


# ---------------------------------------------------------------------------
# Builder: determinism and content
# ---------------------------------------------------------------------------


def test_contract_is_deterministic_and_hash_shaped():
    a, b = _build(), _build()
    assert a == b
    hashes = ec.contract_hashes(a)
    assert hashes == ec.contract_hashes(b)
    for value in hashes.values():
        assert re.fullmatch(r"sha256:[0-9a-f]{64}", value)
    assert a["schema"] == ec.SCHEMA_VERSION == "live-execution-contract/v1"
    assert set(a) == {"schema", "live_strategy_id", "executable", "cost_model", "links"}


def test_hash_ignores_key_order_and_numeric_representation():
    reordered = _inputs(winner__parameters={"lookback": 5, "tp_ticks": 48, "sl_ticks": 24.0})
    reordered["live_strategy"]["contract_size"] = 1  # int vs Decimal("1.0")
    assert ec.contract_hashes(_build(reordered)) == ec.contract_hashes(_build())


def test_volatile_runtime_state_does_not_move_any_hash():
    changed = _inputs(live_strategy__is_enabled=False, live_strategy__current_position=1,
                      live_strategy__daily_pnl=Decimal("999"),
                      live_strategy__execution_status="quarantined",
                      configuration_fingerprint="sha256:" + "d" * 64,
                      has_followers=False)
    assert ec.contract_hashes(_build(changed)) == ec.contract_hashes(_build())


def test_contract_carries_the_frozen_fields():
    c = _build()
    ex = c["executable"]
    assert ex["strategy"]["parameters"] == {"lookback": 5, "sl_ticks": 24, "tp_ticks": 48}
    assert ex["strategy"]["source"]["run_id"] == RUN_ID
    assert ex["strategy"]["source"]["run_found"] is True
    assert ex["instrument"]["feed_instrument_id"] == "ES.v.0"
    assert ex["instrument"]["live_instrument_id"] == "ES.v.0"
    assert ex["sizing"]["resolved_quantity"] == 1
    # Executor-effective timeframe is parameters["base_timeframe"] (default 1m);
    # winners.base_timeframe is selection provenance only.
    assert ex["bars"]["base_timeframe"] == "1m"
    assert ex["strategy"]["source"]["selection_base_timeframe"] == "5m"
    assert ex["bars"]["base_bar"] == "1m"
    assert ex["session"]["timezone"] == "America/New_York"
    assert ex["session"]["start"] == "09:30:00"
    assert ex["session"]["calendar"]["selection"] == "cme-calendar-v1"
    assert ex["orders"]["entry_timing_mode"] == "signal_close"
    assert ex["orders"]["entry_order_format"] == "atomic"
    assert ex["orders"]["entry_order_type"] == "market"
    assert ex["orders"]["bracket"]["tp_ticks"] == 48
    assert ex["orders"]["bracket"]["sl_ticks"] == 24
    assert ex["orders"]["bracket"]["tick_size"] == 0.25
    assert ex["position"]["max_positions"] == 1
    assert ex["position"]["max_entries_per_day"] == 10
    assert ex["limits"]["daily_loss_limit"] == 1000000000
    cost = c["cost_model"]
    assert cost["selection_execution_contract_hash"] == "f" * 64
    assert cost["instrument_economics"]["fee"] == 4
    assert c["links"]["archetype"]["execution_fingerprint"] == "sha256:" + "a" * 64


def test_mini_translation_matches_executor_rule():
    inputs = _inputs(live_strategy__contract_size=Decimal("0.5"))
    inputs["mini_instrument"] = {"id": "MES.v.0", "point_value": 5.0, "tick_value": 1.25}
    ex = _build(inputs)["executable"]
    assert ex["instrument"]["live_instrument_id"] == "MES.v.0"
    assert ex["instrument"]["mini_translated"] is True
    assert ex["sizing"]["resolved_quantity"] == 5
    assert ex["instrument"]["point_value"] == 5
    assert ex["orders"]["bracket"]["tick_size"] == 0.25


def test_bracket_ticks_use_executor_int_truncation():
    ex = _build(_inputs(winner__parameters={"sl_ticks": 24.9, "tp_ticks": "7"}))["executable"]
    assert ex["orders"]["bracket"]["sl_ticks"] == 24
    assert ex["orders"]["bracket"]["tp_ticks"] == 7


def test_missing_run_and_archetype_are_recorded_explicitly():
    inputs = _inputs(run=None, archetype=None)
    c = _build(inputs)
    assert c["executable"]["strategy"]["source"]["run_found"] is False
    assert c["cost_model"]["selection_execution_contract"] is None
    assert c["links"]["archetype"]["execution_fingerprint"] is None


# ---------------------------------------------------------------------------
# Executable vs cost separation
# ---------------------------------------------------------------------------


def test_cost_only_change_moves_cost_hash_not_executable_hash():
    base = ec.contract_hashes(_build())
    for changed in (
        _inputs(instrument__fee=5.0),
        _inputs(run__execution_contract={"identity_hash": "e" * 64}),
        _inputs(winner__edge_fill_model="explicit-stress-fill/v3"),
    ):
        h = ec.contract_hashes(_build(changed))
        assert h["executable_hash"] == base["executable_hash"]
        assert h["cost_hash"] != base["cost_hash"]
        assert h["contract_hash"] != base["contract_hash"]


def test_executable_change_moves_executable_hash_not_cost_hash():
    base = ec.contract_hashes(_build())
    for changed in (
        _inputs(winner__parameters={"sl_ticks": 30, "tp_ticks": 48, "lookback": 5}),
        _inputs(live_strategy__entry_timing_mode="next_bar_open"),
        _inputs(live_strategy__session_end=time(15, 0)),
        _inputs(live_strategy__contract_size=Decimal("2")),
        _inputs(winner__parameters={"sl_ticks": 24, "tp_ticks": 48, "lookback": 5,
                                    "base_timeframe": "15m"}),
    ):
        h = ec.contract_hashes(_build(changed))
        assert h["executable_hash"] != base["executable_hash"]
        assert h["cost_hash"] == base["cost_hash"]


def test_archetype_link_change_is_neither_executable_nor_cost():
    base = ec.contract_hashes(_build())
    h = ec.contract_hashes(_build(_inputs(archetype=None)))
    assert h["executable_hash"] == base["executable_hash"]
    assert h["cost_hash"] == base["cost_hash"]
    assert h["contract_hash"] != base["contract_hash"]


# ---------------------------------------------------------------------------
# Order-format parity with the executor
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fmt,seats,followers", [
    ("atomic", "", False), ("limit", "", False), ("limit", "", True),
    ("atomic", "77", False), ("atomic", "77,9", True), ("garbage", "", False),
])
def test_order_format_matches_executor_resolver(fmt, seats, followers):
    from src.live.executor import StrategyExecutor

    settings = SimpleNamespace(ralph_crosstrade_order_format=fmt,
                               ralph_crosstrade_limit_format_seats=seats,
                               ralph_crosstrade_limit_buffer_ticks=4)
    executor = StrategyExecutor.__new__(StrategyExecutor)
    strategy = SimpleNamespace(id=77, follower_accounts=["F1"] if followers else [])
    with patch("src.config.get_settings", return_value=settings):
        expected = executor._resolve_crosstrade_order_format(strategy)
    assert ec.resolve_entry_order_format(77, followers, vars(settings)) == expected


def test_limit_format_records_marketable_limit_and_buffer():
    settings = dict(SETTINGS, ralph_crosstrade_order_format="limit")
    ex = _build(order_settings=settings)["executable"]
    assert ex["orders"]["entry_order_format"] == "limit"
    assert ex["orders"]["entry_order_type"] == "marketable_limit"
    assert ex["orders"]["limit_buffer_ticks"] == 4
    unbracketed = _build(_inputs(winner__parameters={"lookback": 5}), order_settings=settings)
    assert unbracketed["executable"]["orders"]["entry_order_type"] == "market_unbracketed"


# ---------------------------------------------------------------------------
# Drift comparison
# ---------------------------------------------------------------------------


def test_diff_and_classify():
    first = _build()
    assert ec.classify_drift(ec.diff_contracts(first, copy.deepcopy(first))) == "match"
    cost = _build(_inputs(instrument__fee=9.0))
    d = ec.diff_contracts(first, cost)
    assert d["executable"] == []
    assert [x["path"] for x in d["cost_model"]] == ["instrument_economics.fee"]
    assert ec.classify_drift(d) == "cost_only_drift"
    params = _build(_inputs(winner__parameters={"sl_ticks": 30, "tp_ticks": 48, "lookback": 5}))
    d = ec.diff_contracts(first, params)
    paths = {x["path"] for x in d["executable"]}
    assert {"strategy.parameters.sl_ticks", "orders.bracket.sl_ticks"} <= paths
    assert ec.classify_drift(d) == "executable_drift"
    assert ec.classify_drift(ec.diff_contracts(first, _build(_inputs(archetype=None)))) == "link_only_drift"
    assert ec.classify_drift(None) == "no_contract"


def test_diff_distinguishes_missing_key_from_explicit_null():
    first = _build()
    added = _build(_inputs(winner__parameters={"sl_ticks": 24, "tp_ticks": 48, "lookback": 5,
                                               "new_behavior": None}))
    assert ec.contract_hashes(first)["executable_hash"] != ec.contract_hashes(added)["executable_hash"]
    d = ec.diff_contracts(first, added)
    assert {"path": "strategy.parameters.new_behavior", "reference": "<missing>",
            "current": None} in d["executable"]
    assert ec.classify_drift(d) == "executable_drift"
    # And the reverse direction (key removed).
    assert ec.classify_drift(ec.diff_contracts(added, first)) == "executable_drift"
    # Missing schema on one side is drift, not a match.
    no_schema = {k: v for k, v in first.items() if k != "schema"}
    assert ec.classify_drift(ec.diff_contracts(first, no_schema)) == "executable_drift"


# ---------------------------------------------------------------------------
# Writer: never raises, never blocks
# ---------------------------------------------------------------------------


def test_record_sync_swallows_connection_error():
    @contextmanager
    def broken(**_kw):
        raise RuntimeError("connection refused")
        yield  # pragma: no cover

    assert ec.record_contracts_sync([{"live_strategy_id": 1}], session_factory=broken) is None


def test_record_sync_swallows_statement_timeout():
    class _DB:
        def execute(self, *_a, **_k):
            raise RuntimeError("canceling statement due to statement timeout")

    @contextmanager
    def timing_out(**_kw):
        yield _DB()

    assert ec.record_contracts_sync([{"live_strategy_id": 1}], session_factory=timing_out) is None


def test_record_sync_skips_when_table_absent():
    class _DB:
        def __init__(self):
            self.sql = []

        def execute(self, sql, *_a, **_k):
            self.sql.append(str(sql))
            return SimpleNamespace(scalar=lambda: False)

    db = _DB()

    @contextmanager
    def factory(**_kw):
        yield db

    assert ec.record_contracts_sync([{"live_strategy_id": 1}], session_factory=factory) == 0
    assert len(db.sql) == 1 and "to_regclass" in db.sql[0]


def test_schedule_without_running_loop_returns_false():
    assert ec.schedule_contract_recording([{"live_strategy_id": 1}]) is False


def test_schedule_never_raises_and_is_single_flight(monkeypatch):
    release = threading.Event()
    calls = []

    def slow(views, **kwargs):
        calls.append([v["live_strategy_id"] for v in views])
        release.wait(5)
        raise RuntimeError("db down")

    monkeypatch.setattr(ec, "record_contracts_sync", slow)

    async def scenario():
        assert ec.schedule_contract_recording([{"live_strategy_id": 1}, {"live_strategy_id": 2}]) is True
        # Second call while the first is in flight is dropped, not queued.
        assert ec.schedule_contract_recording([{"live_strategy_id": 3}]) is False
        release.set()
        await ec.wait_for_pending_recording(5)
        assert ec.schedule_contract_recording([{"live_strategy_id": 4}]) is True
        await ec.wait_for_pending_recording(5)

    asyncio.run(scenario())
    assert calls == [[1, 2], [4]]


def test_schedule_returns_immediately_while_write_is_stalled(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(ec, "record_contracts_sync", lambda views, **kw: release.wait(5))

    async def scenario():
        loop = asyncio.get_running_loop()
        start = loop.time()
        assert ec.schedule_contract_recording([{"live_strategy_id": 1}]) is True
        await asyncio.sleep(0)
        assert loop.time() - start < 0.5
        release.set()
        await ec.wait_for_pending_recording(5)

    asyncio.run(scenario())


def test_kill_switch_disables_recording(monkeypatch):
    monkeypatch.setenv("RALPH_EXECUTION_CONTRACT_RECORDING", "0")
    monkeypatch.setattr(ec, "record_contracts_sync", lambda *a, **k: pytest.fail("ran"))

    async def scenario():
        assert ec.schedule_contract_recording([{"live_strategy_id": 1}]) is False

    asyncio.run(scenario())


def test_schedule_swallows_unexpected_scheduling_errors(monkeypatch):
    async def scenario():
        with patch.object(ec, "_executor_pool", side_effect=RuntimeError("boom")):
            assert ec.schedule_contract_recording([{"live_strategy_id": 1}]) is False

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Executor hook
# ---------------------------------------------------------------------------


def test_load_strategies_schedules_recording_after_acknowledgements():
    from src.live.executor import StrategyExecutor

    src = inspect.getsource(StrategyExecutor.load_strategies)
    ack = src.index("self._persist_runtime_acknowledgements()")
    assert ack < src.index("self._schedule_execution_contract_recording()")


def test_executor_hook_never_raises_and_passes_loaded_ids():
    from src.live.executor import StrategyExecutor

    executor = StrategyExecutor.__new__(StrategyExecutor)
    executor.strategies = [SimpleNamespace(id=3), SimpleNamespace(id=9)]
    executor.broker = "crosstrade"
    executor._resolve_crosstrade_order_format = lambda strat: "atomic"
    with patch("src.live.executor.loaded_view_from_strategy",
               side_effect=lambda s, **kw: {"live_strategy_id": s.id, **kw}), \
         patch("src.live.executor.schedule_contract_recording") as sched:
        executor._schedule_execution_contract_recording()
    sched.assert_called_once_with([
        {"live_strategy_id": 3, "broker": "crosstrade", "order_format": "atomic", "limit_buffer_ticks": 4},
        {"live_strategy_id": 9, "broker": "crosstrade", "order_format": "atomic", "limit_buffer_ticks": 4},
    ])
    with patch("src.live.executor.schedule_contract_recording", side_effect=RuntimeError("x")):
        executor._schedule_execution_contract_recording()  # must not raise
    bare = StrategyExecutor.__new__(StrategyExecutor)
    bare._schedule_execution_contract_recording()  # no strategies/broker attrs


def _reload_with_rows(row):
    """Run the REAL executor _reload_strategies over one fake DB row and capture
    the frozen views it hands to the writer."""
    from tests.test_2022_activation_policy import (
        _EligibilitySnapshotDB, _NoopContextWithDB, _reload_executor,
    )

    executor = _reload_executor()
    db = _EligibilitySnapshotDB(row)
    with patch("src.live.executor.get_db", return_value=_NoopContextWithDB(db)), \
         patch("src.live.executor.canonical_ibkr_instrument_id", return_value="ES.v.0"), \
         patch("src.live.executor.schedule_contract_recording") as sched:
        asyncio.run(executor._reload_strategies())
    assert sched.call_count == 1
    return executor, sched.call_args.args[0]


def _loaded_row(**overrides):
    from tests.test_2022_activation_policy import _candidate

    row = _candidate(is_enabled=True, entry_eligible=True)
    row.parameters = {"sl_ticks": 24, "tp_ticks": 48, "base_timeframe": "5m"}
    row.configuration_fingerprint = "sha256:" + "c" * 64
    for key, value in overrides.items():
        setattr(row, key, value)
    return row


def _inputs_for_row(row):
    return {
        "live_strategy": {
            "id": row.id, "winner_id": row.winner_id, "sim_account_id": row.sim_account_id,
            "role": row.role, "contract_size": row.contract_size, "max_positions": row.max_positions,
            "daily_loss_limit": row.daily_loss_limit, "max_drawdown": row.max_drawdown,
            "session_start": row.session_start, "session_end": row.session_end,
            "trading_days": row.trading_days, "entry_timing_mode": row.entry_timing_mode,
            "executor_revision": row.executor_revision, "archetype_key": None,
            "broker_account_name": row.broker_account_name,
        },
        "winner": {"id": row.winner_id, "name": row.winner_name,
                   "strategy_type_id": row.strategy_type_id, "instrument_id": row.instrument_id,
                   "parameters": copy.deepcopy(row.parameters)},
        "instrument": {"id": row.instrument_id, "point_value": row.point_value,
                       "tick_value": row.tick_value},
        "mini_instrument": None, "run": None, "archetype": None,
        "has_followers": bool(row.follower_accounts),
        "configuration_fingerprint": row.configuration_fingerprint,
    }


def test_db_resolved_view_matches_what_the_real_executor_loaded():
    row = _loaded_row()
    _executor, views = _reload_with_rows(row)
    with patch("src.config.get_settings", return_value=SimpleNamespace(**SETTINGS)):
        resolved = ec.view_from_inputs(_inputs_for_row(row), order_settings=SETTINGS)
    assert views == [resolved]
    assert views[0]["orders"]["sl_ticks"] == 24
    assert views[0]["parameters"]["base_timeframe"] == "5m"


def test_recorded_contract_is_the_loaded_one_even_if_db_changes_before_write():
    row = _loaded_row()
    executor, views = _reload_with_rows(row)
    unchanged = _inputs_for_row(row)
    # The in-memory strategy mutates AFTER load (this dict is the same object
    # the fake row holds); the frozen view must not follow it.
    executor.strategies[0].parameters["sl_ticks"] = 99
    assert views[0]["parameters"]["sl_ticks"] == 24
    later = _inputs_for_row(row)
    later["instrument"]["tick_value"] = 25.0          # not covered by the guard
    later["instrument"]["fee"] = 9.0
    contract = ec.contract_from_inputs(later, views[0])
    assert contract["executable"]["orders"]["bracket"]["sl_ticks"] == 24
    assert contract["executable"]["strategy"]["parameters"]["sl_ticks"] == 24
    assert contract["executable"]["orders"]["bracket"]["tick_size"] == 0.25
    # A winner-params change since load is detected and the write is skipped
    # (Sol repro: loaded sl_ticks=24, DB now 30) rather than recording 30.
    changed = _inputs_for_row(row)
    changed["winner"]["parameters"]["sl_ticks"] = 30
    assert ec.snapshot_matches_db(views[0], changed) is False
    changed_fp = _inputs_for_row(row)
    changed_fp["configuration_fingerprint"] = "sha256:" + "e" * 64
    assert ec.snapshot_matches_db(views[0], changed_fp) is False
    assert ec.snapshot_matches_db(views[0], unchanged) is True


def test_schedule_deep_copies_views(monkeypatch):
    seen = []
    gate = threading.Event()

    def capture(views, **kw):
        gate.wait(5)
        seen.append(copy.deepcopy(views))

    monkeypatch.setattr(ec, "record_contracts_sync", capture)
    view = {"live_strategy_id": 1, "parameters": {"sl_ticks": 24}}

    async def scenario():
        assert ec.schedule_contract_recording([view]) is True
        view["parameters"]["sl_ticks"] = 30
        gate.set()
        await ec.wait_for_pending_recording(5)

    asyncio.run(scenario())
    assert seen[0][0]["parameters"]["sl_ticks"] == 24


def test_writer_engine_is_isolated_nullpool(monkeypatch):
    from sqlalchemy.pool import NullPool

    import src.database.connection as connection

    monkeypatch.setattr(ec, "_writer_engine_obj", None)
    engine = ec._writer_engine()
    try:
        assert isinstance(engine.pool, NullPool)
        assert engine is not connection.sync_engine
    finally:
        engine.dispose()
        monkeypatch.setattr(ec, "_writer_engine_obj", None)
    src_text = inspect.getsource(ec)
    assert "get_db_bounded" not in src_text and "get_db(" not in src_text.split("def compare_to_first_contract")[0]


# ---------------------------------------------------------------------------
# Loader SQL references only real columns (fixture is the prod snapshot)
# ---------------------------------------------------------------------------


def test_loader_sql_columns_exist_in_schema_snapshot():
    known: dict[str, set[str]] = {}
    for line in SNAPSHOT.read_text().splitlines():
        parts = line.split("|")
        if len(parts) == 3 and parts[0] != "FUNCTION":
            known.setdefault(parts[0], set()).add(parts[1])
    aliases = {"ls": "live_strategies", "w": "winners", "i": "instruments",
               "sa": "sim_accounts", "r": "runs", "av": "archetype_verdicts",
               "pfa": "prop_farm_accounts"}
    sql = ec.LOADER_SQL
    refs = set(re.findall(r"\b(ls|w|i|sa|r|av|pfa)\.([a-z_]+)\b", sql))
    assert refs, "loader SQL should reference aliased columns"
    missing = [f"{a}.{c}" for a, c in sorted(refs) if c not in known[aliases[a]]]
    assert missing == []


# ---------------------------------------------------------------------------
# CLI scripts import and parse
# ---------------------------------------------------------------------------


def _load_script(name):
    path = ROOT / "scripts" / name
    spec = importlib.util.spec_from_file_location(name.removesuffix(".py"), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_backfill_requires_explicit_mode():
    backfill = _load_script("backfill_execution_contracts.py")
    with pytest.raises(SystemExit):
        backfill.parse_args([])
    assert backfill.parse_args(["--dry-run"]).apply is False
    assert backfill.parse_args(["--apply"]).apply is True


def test_report_formats_rows():
    report = _load_script("execution_contract_report.py")
    row = {"live_strategy_id": 7, "status": "cost_only_drift",
           "first": {"contract_hash": "sha256:" + "a" * 64, "source": "backfill"},
           "current": {"contract_hash": "sha256:" + "b" * 64},
           "drift": {"executable": [], "cost_model": [{"path": "instrument_economics.fee"}],
                     "links": []}}
    text = report.format_table([row])
    assert "cost_only_drift" in text and "instrument_economics.fee" in text and "backfill" in text


# ---------------------------------------------------------------------------
# PostgreSQL (RALPH_TEST_PG=docker)
# ---------------------------------------------------------------------------


def _migration_body():
    return "\n".join(
        line for line in MIGRATION.read_text().splitlines()
        if not line.startswith("\\set") and not line.startswith("SET search_path")
        and line.strip() not in {"BEGIN;", "COMMIT;"}
    )


_FIXTURE_DDL = """
CREATE TABLE sim_accounts (id integer PRIMARY KEY, name varchar, broker_account_name varchar,
    tradovate_account_id varchar, is_active boolean DEFAULT true);
CREATE TABLE instruments (id text PRIMARY KEY, point_value real, tick_value real, tick_size real,
    fee real, slippage_ticks integer, slippage_pessimistic_ticks integer);
CREATE TABLE runs (id uuid PRIMARY KEY, code_revision varchar, dataset_hash varchar, engine_version text,
    calendar_version varchar, fill_model_version varchar, source_contract_policy varchar, provenance jsonb);
CREATE TABLE winners (id uuid PRIMARY KEY, name varchar, strategy_type_id text, instrument_id text,
    parameters jsonb, run_id uuid, refined_run_id uuid, base_timeframe varchar, required_timeframes text[],
    best_session varchar, session_selected_window varchar, contract_size real, rule_version varchar,
    edge_fill_model text, edge_gate_version text, metric_version text, metrics_entry_model text);
CREATE TABLE live_strategies (id integer PRIMARY KEY, winner_id uuid, sim_account_id integer, role varchar,
    contract_size numeric, max_positions integer, daily_loss_limit numeric, max_drawdown numeric,
    session_start time, session_end time, trading_days varchar, entry_timing_mode text,
    executor_revision text, archetype_key text, is_enabled boolean);
CREATE TABLE archetype_verdicts (archetype_key text PRIMARY KEY, execution_fingerprint text,
    key_schema_version text, fingerprint_schema_version text);
CREATE TABLE prop_farm_accounts (id serial PRIMARY KEY, sim_account_id integer, account_name text, status varchar);
INSERT INTO sim_accounts VALUES (5, 'SimRalph-77', 'SimRalph-77', '0', true);
INSERT INTO instruments VALUES ('ES.v.0', 50, 12.5, 0.25, 4, 1, 2), ('MES.v.0', 5, 1.25, 0.25, 1, 1, 2);
INSERT INTO runs VALUES ('11111111-1111-1111-1111-111111111111', 'abc', 'ds', 'e1', 'cme-calendar-v1',
    'explicit-baseline-fill/v3', 'front', '{"execution_contract": {"identity_hash": "ff"}}');
INSERT INTO winners VALUES ('22222222-2222-2222-2222-222222222222', 'orb ES', 'orb', 'ES.v.0',
    '{"sl_ticks": 24, "tp_ticks": 48}', '11111111-1111-1111-1111-111111111111', NULL, '5m', '{5m}',
    'RTH', 'RTH', 1, 'r1', 'explicit-baseline-fill/v3', 'g', 'm', 'next_bar_open');
INSERT INTO live_strategies VALUES (77, '22222222-2222-2222-2222-222222222222', 5, 'live', 0.5, 1, NULL,
    NULL, '09:30', '16:00', 'Mon,Tue,Wed,Thu,Fri', 'signal_close', 'stable', 'ES|micro|stop_breakout|mid', true);
INSERT INTO archetype_verdicts VALUES ('ES|micro|stop_breakout|mid', 'sha256:aa', 'archetype-key/v1',
    'execution-fingerprint/v1');
"""


@pytest.fixture
def pg():
    if os.environ.get("RALPH_TEST_PG") != "docker":
        pytest.skip("set RALPH_TEST_PG=docker for isolated PostgreSQL coverage")
    import psycopg2
    from sqlalchemy import create_engine

    schema = "t1901_" + uuid.uuid4().hex
    conn = psycopg2.connect(
        dbname=os.environ["POSTGRES_DB"], user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"], host=os.environ["POSTGRES_HOST"],
        port=int(os.environ["POSTGRES_PORT"]),
    )
    conn.autocommit = True
    engine = create_engine(
        "postgresql+psycopg2://{u}:{p}@{h}:{port}/{d}".format(
            u=os.environ["POSTGRES_USER"], p=os.environ["POSTGRES_PASSWORD"],
            h=os.environ["POSTGRES_HOST"], port=os.environ["POSTGRES_PORT"],
            d=os.environ["POSTGRES_DB"]),
        connect_args={"options": f"-csearch_path={schema}"},
    )
    try:
        with conn.cursor() as cur:
            cur.execute(f'CREATE SCHEMA "{schema}"')
            cur.execute(f'SET search_path TO "{schema}"')
            cur.execute(_FIXTURE_DDL)
            cur.execute(_migration_body())
        yield conn, engine
    finally:
        engine.dispose()
        with conn.cursor() as cur:
            cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        conn.close()


def _factory(engine):
    from sqlalchemy.orm import Session

    @contextmanager
    def factory(statement_timeout="2s", lock_timeout="500ms"):
        with Session(engine) as session, session.begin():
            from src.database.connection import apply_hot_path_timeouts
            apply_hot_path_timeouts(session, statement_timeout, lock_timeout)
            yield session
    return factory


def test_pg_migration_is_idempotent_and_append_only(pg):
    import psycopg2

    conn, engine = pg
    with conn.cursor() as cur:
        cur.execute(_migration_body())  # re-apply
        cur.execute(
            "INSERT INTO live_strategy_execution_contracts (live_strategy_id, schema_version, contract_hash, "
            "executable_hash, cost_hash, contract, source, recorded_by) VALUES "
            "(77, 'live-execution-contract/v1', %s, %s, %s, '{}'::jsonb, 'backfill', 't')",
            ("sha256:" + "1" * 64, "sha256:" + "2" * 64, "sha256:" + "3" * 64),
        )
        for statement in ("UPDATE live_strategy_execution_contracts SET source = 'executor_load'",
                          "DELETE FROM live_strategy_execution_contracts",
                          "TRUNCATE live_strategy_execution_contracts"):
            with pytest.raises(psycopg2.Error, match="append-only|permission denied"):
                cur.execute(statement)
        cur.execute("SELECT count(*) FROM live_strategy_execution_contracts")
        assert cur.fetchone()[0] == 1
        with pytest.raises(psycopg2.errors.CheckViolation):
            cur.execute(
                "INSERT INTO live_strategy_execution_contracts (live_strategy_id, schema_version, "
                "contract_hash, executable_hash, cost_hash, contract, source, recorded_by) VALUES "
                "(77, 'live-execution-contract/v1', 'md5:x', %s, %s, '{}'::jsonb, 'activation', 't')",
                ("sha256:" + "2" * 64, "sha256:" + "3" * 64),
            )


def test_pg_writer_records_once_and_compare_detects_drift(pg):
    conn, engine = pg
    factory = _factory(engine)
    settings = SETTINGS
    with factory() as db:
        loaded = [ec.view_from_inputs(i, order_settings=settings)
                  for i in ec.load_contract_inputs(db, [77])]
    assert ec.record_contracts_sync(loaded, session_factory=factory) == 1
    assert ec.record_contracts_sync(loaded, session_factory=factory) == 0
    with conn.cursor() as cur:
        cur.execute("SELECT contract, contract_hash, executable_hash, cost_hash, source, winner_id::text "
                    "FROM live_strategy_execution_contracts")
        rows = cur.fetchall()
    assert len(rows) == 1
    contract, chash, xhash, khash, source, winner_id = rows[0]
    # Stored JSON re-hashes to the stored hashes (jsonb round-trip is stable).
    assert ec.contract_hashes(contract) == {
        "contract_hash": chash, "executable_hash": xhash, "cost_hash": khash}
    assert source == "executor_load" and winner_id == WINNER_ID
    assert contract["executable"]["instrument"]["live_instrument_id"] == "MES.v.0"
    assert contract["executable"]["sizing"]["resolved_quantity"] == 5
    assert contract["links"]["archetype"]["execution_fingerprint"] == "sha256:aa"

    with factory() as db:
        assert ec.compare_to_first_contract(db, 77, order_settings=settings)["status"] == "match"

    # Cost-only change: instrument fee.
    with conn.cursor() as cur:
        cur.execute("UPDATE instruments SET fee = 5 WHERE id = 'ES.v.0'")
    with factory() as db:
        result = ec.compare_to_first_contract(db, 77, order_settings=settings)
    assert result["status"] == "cost_only_drift"

    # Mutable winner params change AFTER the load snapshot: the stale snapshot
    # is not recorded (never a contract that differs from what was loaded)...
    with conn.cursor() as cur:
        cur.execute("UPDATE winners SET parameters = '{\"sl_ticks\": 30, \"tp_ticks\": 48}'")
    assert ec.record_contracts_sync(loaded, session_factory=factory) == 0
    # ...the executor reloads on that change and records the new loaded view;
    # the FIRST contract stays the reference.
    with factory() as db:
        reloaded = [ec.view_from_inputs(i, order_settings=settings)
                    for i in ec.load_contract_inputs(db, [77])]
    assert reloaded[0]["orders"]["sl_ticks"] == 30
    assert ec.record_contracts_sync(reloaded, session_factory=factory) == 1
    with factory() as db:
        result = ec.compare_to_first_contract(db, 77, order_settings=settings)
    assert result["status"] == "executable_drift"
    assert result["first"]["contract_hash"] == chash
    assert "strategy.parameters.sl_ticks" in {d["path"] for d in result["drift"]["executable"]}
    assert result["recorded_count"] == 2
    assert result["latest"]["contract_hash"] != chash

    # Backfill path: dry-run writes nothing, apply records 'backfill' only for new hashes.
    with factory() as db:
        planned = ec.plan_backfill(db, order_settings=settings)
    assert [p["live_strategy_id"] for p in planned] == [77]
    assert planned[0]["already_recorded"] is True
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM live_strategy_execution_contracts")
        assert cur.fetchone()[0] == 2
    assert json.dumps(planned[0]["hashes"])  # serialisable for the CLI


def test_pg_default_writer_never_checks_out_the_trading_pool(pg, monkeypatch):
    """The default session factory writes through its own NullPool engine; the
    trading pool (src.database.connection.sync_engine) sees zero checkouts."""
    from sqlalchemy import create_engine, event
    from sqlalchemy.pool import NullPool

    import src.database.connection as connection

    conn, engine = pg
    with conn.cursor() as cur:
        cur.execute("SHOW search_path")
        search_path = cur.fetchone()[0]
    writer = create_engine(engine.url.render_as_string(hide_password=False), poolclass=NullPool,
                           connect_args={"options": f"-csearch_path={search_path}"})
    monkeypatch.setattr(ec, "_writer_engine", lambda: writer)
    checkouts = []
    listener = lambda *a: checkouts.append(1)  # noqa: E731
    event.listen(connection.sync_engine.pool, "checkout", listener)
    try:
        with _factory(engine)() as db:
            loaded = [ec.view_from_inputs(i, order_settings=SETTINGS)
                      for i in ec.load_contract_inputs(db, [77])]
        assert ec.record_contracts_sync(loaded) == 1  # default (isolated) factory
    finally:
        event.remove(connection.sync_engine.pool, "checkout", listener)
        writer.dispose()
    assert checkouts == []


def test_report_exit_codes_distinguish_indeterminate():
    report = _load_script("execution_contract_report.py")
    assert report.exit_code([]) == 0
    assert report.exit_code([{"status": "match"}, {"status": "cost_only_drift"},
                             {"status": "link_only_drift"}]) == 0
    assert report.exit_code([{"status": "match"}, {"status": "executable_drift"}]) == 1
    assert report.exit_code([{"status": "no_contract"}]) == 1
    assert report.exit_code([{"status": "current_unavailable"}]) == 2
    # Indeterminate wins over drift: an unevaluated seat could hide drift.
    assert report.exit_code([{"status": "executable_drift"},
                             {"status": "current_unavailable"}]) == 2
    assert report.exit_code([{"status": "something_new"}]) == 2


def test_report_main_returns_2_for_current_unavailable(monkeypatch):
    report = _load_script("execution_contract_report.py")

    class _DB:
        def execute(self, *_a, **_k):
            return SimpleNamespace(fetchall=lambda: [(5,)])

    @contextmanager
    def fake_get_db():
        yield _DB()

    monkeypatch.setattr("src.database.connection.get_db", fake_get_db)
    monkeypatch.setattr(ec, "compare_to_first_contract",
                        lambda db, sid, **kw: {"live_strategy_id": sid, "status": "current_unavailable",
                                               "first": None, "current": None, "drift": None})
    assert report.main(["--json"]) == 2


def test_kill_switch_skips_snapshot_capture_in_executor(monkeypatch):
    from src.live.executor import StrategyExecutor

    monkeypatch.setenv("RALPH_EXECUTION_CONTRACT_RECORDING", "off")
    executor = StrategyExecutor.__new__(StrategyExecutor)
    executor.strategies = [SimpleNamespace(id=3)]
    executor.broker = "crosstrade"
    executor._resolve_crosstrade_order_format = lambda s: pytest.fail("order format resolved")
    with patch("src.live.executor.loaded_view_from_strategy",
               side_effect=AssertionError("snapshot captured")) as view, \
         patch("src.live.executor.schedule_contract_recording") as sched, \
         patch("src.config.get_settings", side_effect=AssertionError("settings read")):
        executor._schedule_execution_contract_recording()
    view.assert_not_called()
    sched.assert_not_called()
    monkeypatch.setenv("RALPH_EXECUTION_CONTRACT_RECORDING", "1")
    assert ec.recording_enabled() is True
