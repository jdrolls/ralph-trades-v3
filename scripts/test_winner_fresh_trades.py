"""Pure payload tests for the #1013 fresh-winner-trades producer."""

from __future__ import annotations

import importlib
import json
import sys
import types
from datetime import datetime
from pathlib import Path

import pandas as pd

try:
    import pytest
except ModuleNotFoundError:
    pytest = None


def _shim_key(key: str) -> bool:
    return (
        key == "sqlalchemy"
        or key.startswith("sqlalchemy.")
        or key == "requests"
        or key == "src"
        or key.startswith("src.")
        or key == "refresh_winner_scores"
        or key == "bulk_refresh_winners"
    )


def _restore_sys_modules():
    """Restore the engine-import shims after each test."""
    before = {key: sys.modules[key] for key in list(sys.modules) if _shim_key(key)}
    try:
        yield
    finally:
        for key in [key for key in list(sys.modules) if _shim_key(key)]:
            sys.modules.pop(key, None)
        sys.modules.update(before)


if pytest is not None:
    _restore_sys_modules = pytest.fixture(autouse=True)(_restore_sys_modules)


def install_import_shims() -> None:
    """Install the module-load symbols refresh_winner_scores requires."""
    sqlalchemy = types.ModuleType("sqlalchemy")
    sqlalchemy.text = lambda sql: sql
    sys.modules["sqlalchemy"] = sqlalchemy

    requests = types.ModuleType("requests")
    requests.post = lambda *args, **kwargs: None
    sys.modules["requests"] = requests

    src = types.ModuleType("src")
    src.__path__ = []
    sys.modules["src"] = src

    database = types.ModuleType("src.database")
    database.__path__ = []
    sys.modules["src.database"] = database
    connection = types.ModuleType("src.database.connection")
    connection.get_db = lambda: None
    connection.sync_engine = types.SimpleNamespace(dispose=lambda: None)
    sys.modules["src.database.connection"] = connection

    data = types.ModuleType("src.data")
    data.__path__ = []
    sys.modules["src.data"] = data
    loader = types.ModuleType("src.data.loader")
    loader.DataLoader = type("DataLoader", (), {})
    sys.modules["src.data.loader"] = loader

    strategies = types.ModuleType("src.strategies")
    strategies.get_strategy = lambda strategy_type_id: None
    sys.modules["src.strategies"] = strategies

    backtest = types.ModuleType("src.backtest")
    backtest.__path__ = []
    sys.modules["src.backtest"] = backtest
    vectorized = types.ModuleType("src.backtest.vectorized")
    vectorized.VectorizedBacktester = type("VectorizedBacktester", (), {})
    sys.modules["src.backtest.vectorized"] = vectorized
    # refresh_winner_scores.py:60 imports this; without the shim every test in
    # this file dies at module import with ModuleNotFoundError.
    signal_align = types.ModuleType("src.backtest.signal_align")
    signal_align.align_signals_to_1m = lambda *args, **kwargs: None
    sys.modules["src.backtest.signal_align"] = signal_align
    execution_profile = types.ModuleType("src.backtest.execution_profile")
    execution_profile.build_instrument_backtest_config = lambda *args, **kwargs: {}
    sys.modules["src.backtest.execution_profile"] = execution_profile

    core = types.ModuleType("src.core")
    core.__path__ = []
    sys.modules["src.core"] = core
    apex = types.ModuleType("src.core.apex")
    apex.ApexPhaseSimulator = type("ApexPhaseSimulator", (), {"INSTRUMENT_CONFIG": {}})
    sys.modules["src.core.apex"] = apex

    live = types.ModuleType("src.live")
    live.__path__ = []
    sys.modules["src.live"] = live
    session = types.ModuleType("src.live.session")
    session.get_session_config = lambda *args, **kwargs: None
    sys.modules["src.live.session"] = session


def import_refresh_module():
    """Import refresh_winner_scores after its engine dependencies are shimmed."""
    install_import_shims()
    scripts_dir = Path(__file__).resolve().parent
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    sys.modules.pop("refresh_winner_scores", None)
    return importlib.import_module("refresh_winner_scores")


def import_bulk_module():
    scripts_dir = Path(__file__).resolve().parent
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    sys.modules.pop("bulk_refresh_winners", None)
    return importlib.import_module("bulk_refresh_winners")


def build_payload(trades_df, fresh_data_end, window_days: int = 30, window_end=None) -> dict:
    return import_refresh_module().build_fresh_trades_payload(
        trades_df, fresh_data_end, window_end=window_end or fresh_data_end,
        window_days=window_days
    )


def test_windows_to_same_trailing_30d_as_recent_score():
    df = pd.DataFrame({
        "EntryTime": pd.to_datetime(["2026-01-01", "2026-01-25", "2026-02-10", "2026-02-28"]),
        "ExitTime": pd.to_datetime(["2026-01-02", "2026-01-26", "2026-02-11", "2026-03-01"]),
        "Direction": ["Long", "Short", "Long", "Short"],
        "EntryPrice": [100, 101, 102, 103],
        "ExitPrice": [101, 100, 103, 102],
        "ExitReason": ["TP", "SL", "TP", "SL"],
        "Profit": [10, -10, 20, -20],
    })

    payload = build_payload(
        df, datetime(2026, 3, 2), window_days=30,
        window_end=datetime(2026, 3, 20),
    )

    assert [trade["Profit"] for trade in payload["trades"]] == [-20.0]
    assert payload["data_start"] == pd.Timestamp("2026-02-18")


def test_record_shape_and_types():
    df = pd.DataFrame({
        "EntryTime": [pd.Timestamp("2026-03-01T09:30:00")],
        "ExitTime": [pd.Timestamp("2026-03-01T10:15:00")],
        "Direction": ["Long"],
        "EntryPrice": [100],
        "ExitPrice": [101],
        "ExitReason": ["TP"],
        "Profit": [12],
        "TransactionCost": [3.1],
        "CostModelVersion": ["round-trip-cost/v2"],
        "FillModelVersion": ["explicit-baseline-fill/v2"],
        "CostModelHash": ["cost-hash"],
        "FillModelHash": ["fill-hash"],
        "ExecutionAssumptionsHash": ["execution-hash"],
        "ContractQuantity": [1.0],
        "ContractQuantityUnit": ["mini_contract_equivalent"],
    })

    record = build_payload(df, datetime(2026, 3, 2))["trades"][0]

    assert set(record) == {
        "EntryTime", "ExitTime", "CloseTime", "Direction", "EntryPrice",
        "ExitPrice", "ExitReason", "Profit", "TransactionCost",
        "CostModelVersion", "FillModelVersion", "CostModelHash",
        "FillModelHash", "ExecutionAssumptionsHash", "ContractQuantity",
        "ContractQuantityUnit",
    }
    assert all(isinstance(record[key], str) for key in ("EntryTime", "ExitTime", "CloseTime"))
    assert all(type(record[key]) is float for key in ("EntryPrice", "ExitPrice", "Profit"))
    assert record["CloseTime"] == record["ExitTime"]
    assert record["TransactionCost"] == 3.1
    assert record["ExecutionAssumptionsHash"] == "execution-hash"

    missing = build_payload(pd.DataFrame({
        "EntryTime": [pd.NaT],
        "ExitTime": [pd.Timestamp("2026-03-02T10:15:00")],
        "Direction": [None],
        "EntryPrice": [float("nan")],
        "ExitPrice": [float("nan")],
        "ExitReason": [None],
        "Profit": [float("nan")],
    }), datetime(2026, 3, 3))["trades"][0]
    assert missing["EntryTime"] is None
    assert missing["ExitTime"] == missing["CloseTime"]
    assert all(missing[key] is None for key in (
        "Direction", "EntryPrice", "ExitPrice", "ExitReason", "Profit",
        "TransactionCost", "CostModelVersion", "FillModelVersion",
        "CostModelHash", "FillModelHash", "ExecutionAssumptionsHash",
        "ContractQuantity", "ContractQuantityUnit",
    ))


def test_profit_passthrough():
    df = pd.DataFrame({
        "EntryTime": [pd.Timestamp("2026-03-01")],
        "ExitTime": [pd.Timestamp("2026-03-02")],
        "Direction": ["Long"],
        "EntryPrice": [100.0],
        "ExitPrice": [101.0],
        "ExitReason": ["TP"],
        "Profit": [123.45],
    })

    assert build_payload(df, datetime(2026, 3, 3))["trades"][0]["Profit"] == 123.45


def test_non_finite_floats_are_none_and_payload_is_json_safe():
    # inf/-inf survive pd.notna (they are not NaN); without the finite-guard they would
    # serialize to an `Infinity` token and break CAST(:trades AS jsonb) at the upsert (#1013).
    import json

    df = pd.DataFrame({
        "EntryTime": [pd.Timestamp("2026-03-01")],
        "ExitTime": [pd.Timestamp("2026-03-02")],
        "Direction": ["Long"],
        "EntryPrice": [float("inf")],
        "ExitPrice": [float("-inf")],
        "ExitReason": ["TP"],
        "Profit": [float("inf")],
    })

    record = build_payload(df, datetime(2026, 3, 3))["trades"][0]
    assert record["EntryPrice"] is None
    assert record["ExitPrice"] is None
    assert record["Profit"] is None
    # allow_nan=False rejects any Infinity/NaN token — proves the payload is valid jsonb input.
    json.dumps(build_payload(df, datetime(2026, 3, 3))["trades"], allow_nan=False)


def test_empty_df_returns_empty():
    fresh_data_end = datetime(2026, 3, 3)
    expected = {
        "trades": [],
        "data_start": pd.Timestamp("2026-02-17"),
        "data_end": fresh_data_end,
        "window_days": 14,
    }

    assert build_payload(None, fresh_data_end, window_days=14) == expected
    assert build_payload(pd.DataFrame(), fresh_data_end, window_days=14) == expected


class _Nested:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        self.db.in_savepoint = True
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.db.in_savepoint = False
        return False


class RecordingDb:
    """Small transaction fake that models payload failure isolation."""

    def __init__(self, fail_payload=False):
        self.fail_payload = fail_payload
        self.in_savepoint = False
        self.poisoned = False
        self.calls = []
        self.commits = 0

    def execute(self, sql, params=None):
        sql = str(sql)
        params = dict(params or {})
        self.calls.append((sql, params))
        if self.fail_payload and "INSERT INTO winner_fresh_trades" in sql:
            if not self.in_savepoint:
                self.poisoned = True
            raise RuntimeError("synthetic payload upsert failure")
        return self

    def begin_nested(self):
        return _Nested(self)

    def commit(self):
        if self.poisoned:
            raise RuntimeError("transaction poisoned")
        self.commits += 1


def _computed(payload, run_ts):
    return {
        "winner_id": "winner-all-fleet",
        "strategy_type": "trend",
        "instrument": "ES.v.0",
        "old_score": 80.0,
        "error": None,
        "trigger": "weekly",
        "run_ts": run_ts,
        "fresh_score": 75.0,
        "fresh_data_end": payload["data_end"],
        "fresh_net_profit": 500.0,
        "fresh_total_trades": len(payload["trades"]),
        "fresh_win_rate": 0.5,
        "fresh_profit_factor": 1.5,
        "fresh_max_drawdown": 100.0,
        "fresh_avg_trade": 25.0,
        "fresh_data_start": payload["data_start"],
        "fresh_data_days": 30,
        "forward_score": 70.0,
        "recent_score": 60.0,
        "fresh_trades_payload": payload,
    }


def _winner():
    return {
        "id": "winner-all-fleet",
        "strategy_type_id": "trend",
        "instrument_id": "ES.v.0",
        "parameters": {},
        "created_at": datetime(2026, 1, 1),
        "apex_potential_score": 80.0,
        "status": "validated",
    }


def _assert_scoped_synchronized_writes(db, run_ts):
    assert len(db.calls) == 3
    sql = [statement for statement, _params in db.calls]
    assert "UPDATE winners" in sql[0]
    assert "INSERT INTO winner_score_history" in sql[1]
    assert "INSERT INTO winner_fresh_trades" in sql[2]
    assert all("live_strategies" not in statement for statement in sql)

    score_params = db.calls[0][1]
    history_params = db.calls[1][1]
    payload_params = db.calls[2][1]
    assert score_params["now"] == run_ts
    assert history_params["computed_at"] == run_ts
    assert payload_params["computed_at"] == run_ts
    assert payload_params["window_days"] == 30
    assert payload_params["data_end"] == datetime(2026, 3, 3)
    assert json.loads(payload_params["trades"]) == []


def test_standard_refresh_builds_empty_payload_for_non_live_winner(monkeypatch):
    refresh = import_refresh_module()
    calls = []

    def fake_backtest(*args, data_start=None, return_trades=False, **kwargs):
        calls.append({"data_start": data_start, "return_trades": return_trades})
        result = {
            "total_trades": 0,
            "net_profit": 0.0,
            "win_rate": 0.0,
            "profit_factor": 0.0,
            "max_drawdown": 0.0,
            "avg_trade": 0.0,
            "data_start": datetime(2026, 2, 1),
            "data_end": datetime(2026, 3, 3),
            "data_days": 30,
        }
        if return_trades:
            result["trades_df"] = pd.DataFrame()
        return result

    monkeypatch.setattr(refresh, "run_backtest_on_window", fake_backtest)
    computed = refresh.compute_winner_scores(
        _winner(), "weekly", datetime(2026, 3, 4, 12, 0)
    )

    assert calls[0]["return_trades"] is True
    assert calls[2]["return_trades"] is True
    assert computed["fresh_trades_payload"] == {
        "trades": [],
        "data_start": pd.Timestamp("2026-02-02T12:00:00"),
        "data_end": datetime(2026, 3, 3),
        "window_days": 30,
    }


def test_standard_refresh_payload_scope_and_timestamp_sync():
    refresh = import_refresh_module()
    run_ts = datetime(2026, 3, 4, 12, 0, 1, 234567)
    payload = build_payload(pd.DataFrame(), datetime(2026, 3, 3))
    db = RecordingDb()

    refresh.persist_winner_scores(db, _winner(), _computed(payload, run_ts))
    db.commit()

    _assert_scoped_synchronized_writes(db, run_ts)
    assert db.commits == 1


def test_standard_refresh_payload_failure_preserves_score_history_commit():
    refresh = import_refresh_module()
    run_ts = datetime(2026, 3, 4, 12, 0)
    payload = build_payload(pd.DataFrame(), datetime(2026, 3, 3))
    db = RecordingDb(fail_payload=True)

    refresh.persist_winner_scores(db, _winner(), _computed(payload, run_ts))
    db.commit()

    assert db.commits == 1
    assert "UPDATE winners" in db.calls[0][0]
    assert "INSERT INTO winner_score_history" in db.calls[1][0]
    assert "INSERT INTO winner_fresh_trades" in db.calls[2][0]


def _bulk_fresh():
    return {
        "total_trades": 0,
        "net_profit": 0.0,
        "win_rate": 0.0,
        "profit_factor": 0.0,
        "max_drawdown": 0.0,
        "avg_trade": 0.0,
        "data_start": datetime(2026, 2, 1),
        "data_end": datetime(2026, 3, 3),
        "data_days": 30,
    }


def test_bulk_refresh_payload_scope_and_timestamp_sync():
    bulk = import_bulk_module()
    run_ts = datetime(2026, 3, 4, 12, 0, 1, 234567)
    payload = build_payload(pd.DataFrame(), datetime(2026, 3, 3))
    db = RecordingDb()

    bulk.persist_bulk_winner_refresh(
        db,
        wid="winner-all-fleet",
        now=run_ts,
        fresh_score=75.0,
        forward_score=70.0,
        recent_score=60.0,
        fresh=_bulk_fresh(),
        trigger="weekly",
        fresh_trades_payload=payload,
        entry_model="calendar_day",
        text_fn=lambda sql: sql,
    )
    db.commit()

    _assert_scoped_synchronized_writes(db, run_ts)
    assert db.commits == 1


def test_bulk_refresh_payload_failure_preserves_score_history_commit():
    bulk = import_bulk_module()
    run_ts = datetime(2026, 3, 4, 12, 0)
    payload = build_payload(pd.DataFrame(), datetime(2026, 3, 3))
    db = RecordingDb(fail_payload=True)

    bulk.persist_bulk_winner_refresh(
        db,
        wid="winner-all-fleet",
        now=run_ts,
        fresh_score=75.0,
        forward_score=70.0,
        recent_score=60.0,
        fresh=_bulk_fresh(),
        trigger="weekly",
        fresh_trades_payload=payload,
        entry_model="calendar_day",
        text_fn=lambda sql: sql,
    )
    db.commit()

    assert db.commits == 1
    assert "UPDATE winners" in db.calls[0][0]
    assert "INSERT INTO winner_score_history" in db.calls[1][0]
    assert "INSERT INTO winner_fresh_trades" in db.calls[2][0]


def test_bulk_worker_builds_payload_from_every_fresh_backtest():
    source = Path(__file__).with_name("bulk_refresh_winners.py").read_text()
    assert "fresh = _run_window(return_trades=True)" in source
    assert "recent = _run_window(start=recent_start, return_trades=True)" in source
    assert 'recent.get("trades_df")' in source
    assert "fresh_trades_payload = build_fresh_trades_payload(" in source
    assert "persist_bulk_winner_refresh(" in source


def test_bulk_recent_failure_cannot_reuse_a_prior_winners_payload():
    source = Path(__file__).with_name("bulk_refresh_winners.py").read_text()
    recent_block = source[source.index("# 3. RECENT — last 30 days"):source.index("# Persist")]
    assert recent_block.index("recent = None") < recent_block.index("try:")
    assert 'recent.get("trades_df") if recent is not None else None' in recent_block


if __name__ == "__main__":
    tests = [
        test_windows_to_same_trailing_30d_as_recent_score,
        test_record_shape_and_types,
        test_profit_passthrough,
        test_non_finite_floats_are_none_and_payload_is_json_safe,
        test_empty_df_returns_empty,
        test_standard_refresh_payload_scope_and_timestamp_sync,
        test_standard_refresh_payload_failure_preserves_score_history_commit,
        test_bulk_refresh_payload_scope_and_timestamp_sync,
        test_bulk_refresh_payload_failure_preserves_score_history_commit,
        test_bulk_worker_builds_payload_from_every_fresh_backtest,
    ]
    failures = 0
    for test_fn in tests:
        try:
            test_fn()
            print(f"PASS {test_fn.__name__}")
        except Exception as exc:
            failures += 1
            print(f"FAIL {test_fn.__name__}: {exc}")
    if failures:
        raise SystemExit(failures)
    print(f"PASS {len(tests)}/{len(tests)} tests")


# ---------------------------------------------------------------------------
# #1343 -- recent-window metrics (AC7 substrate) and the broken FRESH gate (AC2).
# ---------------------------------------------------------------------------
def _bulk_recent():
    """A trailing-30d compute, deliberately distinct from _bulk_fresh()."""
    return {
        "total_trades": 349,
        "net_profit": 2775.0,
        "win_rate": 0.55,
        "profit_factor": 1.4,
        "max_drawdown": -900.0,
        "avg_trade": 7.95,
        "data_start": datetime(2026, 2, 2),
        "data_end": datetime(2026, 3, 4),
        "data_days": 30,
    }


def test_recent_history_params_map_the_recent_window_not_the_fresh_one():
    bulk = import_bulk_module()
    params = bulk._recent_history_params(_bulk_recent())
    assert params["recent_net_profit"] == 2775.0
    assert params["recent_total_trades"] == 349
    assert params["recent_data_days"] == 30


def test_missing_recent_window_is_null_not_zero():
    # NULL reads as `unmeasured` in the regime views; 0 would read as a real
    # flat month and could manufacture a stopped_working transition.
    bulk = import_bulk_module()
    for empty in (None, {}):
        params = bulk._recent_history_params(empty)
        assert params["recent_net_profit"] is None
        assert params["recent_total_trades"] is None
        assert params["recent_data_days"] is None


def test_bulk_history_row_carries_recent_window_columns():
    bulk = import_bulk_module()
    run_ts = datetime(2026, 3, 4, 12, 0)
    db = RecordingDb()

    bulk.persist_bulk_winner_refresh(
        db,
        wid="winner-recent-cols",
        now=run_ts,
        fresh_score=75.0,
        forward_score=70.0,
        recent_score=21.5,
        fresh=_bulk_fresh(),
        trigger="weekly",
        fresh_trades_payload=build_payload(pd.DataFrame(), datetime(2026, 3, 3)),
        entry_model="calendar_day",
        text_fn=lambda sql: sql,
        recent=_bulk_recent(),
    )

    sql, binds = db.calls[1]
    assert "INSERT INTO winner_score_history" in sql
    assert "recent_net_profit" in sql
    # The recent columns carry the 30d compute...
    assert binds["recent_net_profit"] == 2775.0
    assert binds["recent_total_trades"] == 349
    # ...while the legacy bare columns still carry the FRESH window. Conflating
    # them is exactly the #1343 premise error.
    assert binds["net_profit"] == 0.0
    assert binds["total_trades"] == 0


def test_fresh_failure_still_writes_a_recency_record():
    """AC2: FRESH must not gate the recency record out of existence."""
    bulk = import_bulk_module()
    run_ts = datetime(2026, 3, 4, 12, 0)
    db = RecordingDb()

    bulk.persist_bulk_winner_refresh(
        db,
        wid="winner-fresh-failed",
        now=run_ts,
        fresh_score=None,
        forward_score=None,
        recent_score=21.5,
        fresh=None,
        trigger="weekly",
        fresh_trades_payload=None,
        entry_model="calendar_day",
        text_fn=lambda sql: sql,
        recent=_bulk_recent(),
    )

    update_sql, update_binds = db.calls[0]
    assert "UPDATE winners" in update_sql
    assert "recent_score_at" in update_sql
    # A transient fresh failure must NOT blank a previously-good fresh score.
    assert "fresh_score" not in update_sql
    assert "fresh_data_end" not in update_sql
    assert "fresh_score" not in update_binds

    history_sql, history_binds = db.calls[1]
    assert "INSERT INTO winner_score_history" in history_sql
    assert history_binds["recent_score"] == 21.5
    assert history_binds["recent_net_profit"] == 2775.0
    # No fresh-window payload is fabricated for a window that never ran.
    assert "net_profit" not in history_binds

    # And no winner_fresh_trades write, since there is no fresh payload.
    assert len(db.calls) == 2


def test_fresh_failure_no_longer_skips_the_winner():
    """The `continue` that dropped ~306 winners per sweep must be gone."""
    source = Path(__file__).with_name("bulk_refresh_winners.py").read_text()
    assert "_persist_recency_only" in source
    # The old shape was: `if fresh is None:` -> errors += 1 -> `continue`.
    idx = source.index("if fresh is None:")
    following = source[idx:idx + 200]
    assert "continue" not in following, (
        "FRESH is gating the recency record again; #1343 AC2 regression"
    )


def test_standard_refresh_history_row_carries_recent_window_columns():
    module = import_refresh_module()
    run_ts = datetime(2026, 3, 4, 12, 0)
    payload = build_payload(pd.DataFrame(), datetime(2026, 3, 3))
    db = RecordingDb()
    computed = _computed(payload, run_ts)
    computed.update({
        "recent_net_profit": -3321.0,
        "recent_total_trades": 116,
        "recent_max_drawdown": -4000.0,
        "recent_win_rate": 0.3,
        "recent_data_days": 30,
    })

    module.persist_winner_scores(db, _winner(), computed)

    history = next(
        (sql, binds) for sql, binds in db.calls
        if "INSERT INTO winner_score_history" in sql
    )
    assert history[1]["recent_net_profit"] == -3321.0
    assert history[1]["recent_total_trades"] == 116


# ---------------------------------------------------------------------------
# issue #1762 -- the fresh-trades slice must be dtype-safe. The vectorized
# engine builds ExitTime from ``_utc_datetime_index`` (tz-aware UTC), while
# ``window_end`` is deliberately tz-naive (the DB convention). Comparing them
# raised ``TypeError: Invalid comparison between dtype=datetime64[us, UTC] and
# Timestamp`` on the cold in-memory path — the first sweep after new engine
# code invalidated the backtest cache.
# ---------------------------------------------------------------------------
def _trades_frame(exit_times):
    return pd.DataFrame({
        "EntryTime": [t - pd.Timedelta(hours=1) for t in exit_times],
        "ExitTime": exit_times,
        "Direction": ["Long"] * len(exit_times),
        "EntryPrice": [100.0] * len(exit_times),
        "ExitPrice": [101.0] * len(exit_times),
        "ExitReason": ["TP"] * len(exit_times),
        "Profit": [10.0] * len(exit_times),
    })


def test_tz_aware_exit_time_slices_against_naive_window_end():
    # The production shape: engine-fresh trades (tz-aware us/UTC) vs a naive
    # window_end. Must slice — not raise TypeError — and keep serialized times
    # exactly as passed in (no invented offset suffix).
    exits = pd.to_datetime(
        ["2026-09-01T10:00:00", "2026-09-10T10:00:00", "2026-09-20T10:00:00"],
        utc=True,
    ).as_unit("us")
    df = _trades_frame(exits)

    payload = build_payload(
        df, datetime(2026, 9, 21), window_days=30,
        window_end=datetime(2026, 9, 21),
    )

    assert [t["ExitTime"] for t in payload["trades"]] == [
        "2026-09-01T10:00:00+00:00",
        "2026-09-10T10:00:00+00:00",
        "2026-09-20T10:00:00+00:00",
    ]


def test_naive_exit_time_slice_is_unchanged_and_offset_free():
    # The legacy warm-cache shape (main.py replays cached ISO strings → naive
    # ExitTime): the slice window is unchanged and serialization stays offset-free.
    exits = pd.to_datetime(["2026-09-01T10:00:00", "2026-09-10T10:00:00"])
    df = _trades_frame(exits)

    payload = build_payload(
        df, datetime(2026, 9, 21), window_days=30,
        window_end=datetime(2026, 9, 21),
    )

    assert [t["ExitTime"] for t in payload["trades"]] == [
        "2026-09-01T10:00:00",
        "2026-09-10T10:00:00",
    ]
