"""
Tests for scripts/execution_verify.py.

POLLUTION IMMUNITY: sibling tests mock pandas/src.config in sys.modules; pure
tests are immune by construction. DataFrame tests restore real modules at call
time.
"""

import os
import sys
import types
import importlib.util

import pytest


_HERE = os.path.dirname(os.path.abspath(__file__))
_MOD_PATH = os.path.join(_HERE, "..", "..", "scripts", "execution_verify.py")
_spec = importlib.util.spec_from_file_location("execution_verify_under_test", _MOD_PATH)
xv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(xv)


def _restore_real(module_name):
    sys.modules.pop(module_name, None)
    return importlib.import_module(module_name)


@pytest.fixture
def real_pandas():
    return _restore_real("pandas")


@pytest.fixture
def real_numpy():
    return _restore_real("numpy")


class _FakeResult:
    def __init__(self, rowcount=1, rows=None):
        self.rowcount = rowcount
        self._rows = rows or []

    def fetchall(self):
        return self._rows


class _FakeDB:
    def __init__(self, rowcount=1):
        self.rowcount = rowcount
        self.calls = []

    def execute(self, stmt, params=None):
        self.calls.append((str(stmt), params or {}))
        return _FakeResult(self.rowcount)


class _Args:
    window_days = xv.DEFAULT_WINDOW_DAYS
    min_matched = xv.DEFAULT_MIN_MATCHED
    t1_rate = xv.DEFAULT_T1_RATE_THRESHOLD
    min_regimes = xv.DEFAULT_MIN_REGIMES
    min_sessions = xv.DEFAULT_MIN_SESSIONS
    band_ticks = xv.DEFAULT_BAND_TICKS
    timing_tol_secs = xv.DEFAULT_TIMING_TOL_SECS
    dry_run = False


def _pair(action_bt, action_live, ep_bt, xp_bt, ep_live, xp_live,
          t_bt=0.0, t_live=0.0, size_live=1, size_bt=1):
    bt_trade = {
        "action": action_bt,
        "size": size_bt,
        "entry_price": ep_bt,
        "exit_price": xp_bt,
        "entry_time_s": t_bt,
    }
    live_trade = {
        "action": action_live,
        "size": size_live,
        "entry_price": ep_live,
        "exit_price": xp_live,
        "opened_at_s": t_live,
    }
    return bt_trade, live_trade


def _session(day, pairs, bars, unmatched_bt=0, unmatched_live=0):
    return {
        "session_date": day,
        "pairs": pairs,
        "session_bars": bars,
        "unmatched_bt": unmatched_bt,
        "unmatched_live": unmatched_live,
    }


def test_known_good_replay_validates_t0_zero():
    pairs1 = [_pair("Buy", "Buy", 100.0 + i, 101.0 + i, 100.25 + i, 101.25 + i) for i in range(10)]
    pairs2 = [_pair("Sell", "Sell", 200.0 + i, 199.0 + i, 200.25 + i, 199.25 + i) for i in range(10)]
    sessions = [
        _session(xv.date(2026, 1, 1), pairs1, [100, 100.2, 100.4, 100.8, 101.0]),
        _session(xv.date(2026, 1, 2), pairs2, [100, 100.5, 99.7, 100.8, 99.6]),
        _session(xv.date(2026, 1, 3), [], [100, 100]),
    ]
    acc = xv.accumulate_window(sessions, 4, 0.25, 180, True)
    status, reason = xv.decide_execution_verdict(
        acc["t0"], acc["t1"], acc["t2"], acc["matched"], acc["regimes"],
        acc["sessions"], acc["roll_intersected"], acc["pnl_gap"], 20, 0.90, 2, 2,
    )
    assert acc["t0"] == 0
    assert acc["matched"] == 20
    assert status == "execution_verified", reason


@pytest.mark.parametrize(
    "session",
    [
        _session(xv.date(2026, 1, 1), [_pair("Buy", "Buy", 100, 101, 100, 101)], [100, 101], unmatched_live=1),
        _session(xv.date(2026, 1, 1), [_pair("Buy", "Buy", 100, 101, 100, 101)], [100, 101], unmatched_bt=1),
        _session(xv.date(2026, 1, 1), [_pair("Buy", "Sell", 100, 101, 100, 101)], [100, 101]),
        _session(xv.date(2026, 1, 1), [_pair("Buy", "Buy", 100, 101, 100, 101, size_live=2)], [100, 101]),
    ],
)
def test_t0_blockers_quarantine(session):
    acc = xv.accumulate_window([session], 4, 0.25, 180, True)
    status, reason = xv.decide_execution_verdict(
        acc["t0"], acc["t1"], acc["t2"], acc["matched"], acc["regimes"],
        acc["sessions"], acc["roll_intersected"], acc["pnl_gap"], 1, 0.90, 1, 1,
    )
    assert acc["t0"] >= 1
    assert status == "quarantined"
    assert "T0" in reason


def test_cumulative_not_per_day():
    pairs1 = [_pair("Buy", "Buy", 100.0 + i, 101.0 + i, 100.0 + i, 101.0 + i) for i in range(10)]
    pairs2 = [_pair("Sell", "Sell", 200.0 + i, 199.0 + i, 200.0 + i, 199.0 + i) for i in range(10)]
    sessions = [
        _session(xv.date(2026, 1, 1), pairs1, [100, 100.2, 100.4, 100.8, 101.0]),
        _session(xv.date(2026, 1, 2), pairs2, [100, 100.5, 99.7, 100.8, 99.6]),
    ]
    acc = xv.accumulate_window(sessions, 4, 0.25, 180, True)
    status, reason = xv.decide_execution_verdict(
        acc["t0"], acc["t1"], acc["t2"], acc["matched"], acc["regimes"],
        acc["sessions"], acc["roll_intersected"], acc["pnl_gap"], 20, 0.90, 2, 2,
    )
    assert acc["matched"] == 20
    assert status == "execution_verified", reason


def test_basis_corrected_band_not_byte_equality():
    pairs = [
        _pair("Buy", "Buy", 100.0 + i, 101.0 + i, 125.0 + i, 126.0 + i)
        for i in range(20)
    ]
    sessions = [_session(xv.date(2026, 1, 1), pairs, [100, 100.2, 100.4, 100.8, 101.0])]
    acc = xv.accumulate_window(sessions, 4, 0.25, 180, True)
    assert acc["t1"] == 20
    assert acc["t2"] == 0


def test_persist_rowcount_two_raises():
    db = _FakeDB(rowcount=2)
    with pytest.raises(RuntimeError):
        xv._persist(db, 123, "verifying", "exec_failed", 0, 0, 0, 0, 0, 0.0, "bad", False)


def test_persist_rowcount_one_ok():
    db = _FakeDB(rowcount=1)
    xv._persist(db, 123, "verifying", "exec_failed", 0, 0, 0, 0, 0, 0.0, "bad", False)
    assert len(db.calls) == 1
    assert db.calls[0][1]["s"] == "exec_failed"


def test_persist_dry_run_noop():
    db = _FakeDB(rowcount=1)
    xv._persist(db, 123, "verifying", "exec_failed", 0, 0, 0, 0, 0, 0.0, "bad", True)
    assert db.calls == []


def test_persist_pending_uses_two_updates_and_no_direct_verify_jump():
    db = _FakeDB(rowcount=1)
    xv._persist(db, 123, "pending", "execution_verified", 0, 20, 0, 20, 2, 0.0, "ok", False)
    assert len(db.calls) == 2
    first_stmt, first_params = db.calls[0]
    second_stmt, second_params = db.calls[1]
    assert "execution_status='verifying'" in first_stmt
    assert first_params["sid"] == 123
    assert second_params["s"] == "execution_verified"
    assert not ("execution_status=:s" in first_stmt and first_params.get("s") == "execution_verified")


def test_defer_failsafe():
    status, _ = xv.decide_execution_verdict(0, 1, 0, 1, 1, 1, True, 0.0, 20, 0.90, 1, 1)
    assert status == "verifying"
    status, _ = xv.decide_execution_verdict(0, 20, 0, 20, 2, 2, False, 0.0, 20, 0.90, 2, 2)
    assert status == "verifying"

    bt, live = _pair("Buy", "Buy", None, 101.0, 100.0, 101.0)
    assert xv.classify_trade_tier(bt, live, 4, 0.25, 0.0, 180) == "DEFER"
    acc = xv.accumulate_window([_session(xv.date(2026, 1, 1), [(bt, live)], [100, 101])], 4, 0.25, 180, True)
    assert acc["error_defer"] is True


def test_classify_session_regime_pure_cases():
    assert xv.classify_session_regime([]) == "low_vol"
    assert xv.classify_session_regime([100]) == "low_vol"
    assert xv.classify_session_regime([100, 101, 99, 102, 98, 103]) == "high_vol"
    assert xv.classify_session_regime([100, 100.2, 100.4, 100.7, 101.0]) == "trend"


def test_expected_contract_qty_resolution():
    # >=1.0 -> int(contract_size); <1.0 -> mini resolution int(round(cs*10)); floored at 1.
    assert xv._expected_contract_qty(1) == 1
    assert xv._expected_contract_qty(1.0) == 1
    assert xv._expected_contract_qty(2.0) == 2
    assert xv._expected_contract_qty(3) == 3
    assert xv._expected_contract_qty(0.5) == 5      # mini seat: 0.5 -> 5 contracts
    assert xv._expected_contract_qty(0.2) == 2      # mini seat: 0.2 -> 2 contracts
    assert xv._expected_contract_qty(None) == 1     # fail-safe default
    assert xv._expected_contract_qty(0) == 1        # non-positive floored to 1
    assert xv._expected_contract_qty(-3) == 1       # garbage floored to 1


def test_expected_contract_qty_removes_false_size_t0():
    # F1 regression: a 2x seat trades size 2 live; with the resolved baseline this is T1, NOT
    # a size-mismatch T0 (the old literal-1 baseline quarantined every contract_size>1 seat).
    qty = xv._expected_contract_qty(2.0)
    bt, live = _pair("Buy", "Buy", 100.0, 101.0, 100.0, 101.0, size_live=qty, size_bt=qty)
    assert xv.classify_trade_tier(bt, live, 4, 0.25, 0.0, 180) == "T1"


def test_build_session_pairs_no_live_reuse():
    # F2 regression: two same-direction BT entries but only ONE mapped live trade must yield a
    # SINGLE pair (the live index is consumed once) — not two (which inflated matched/T1/T2).
    bt_entries = [{"time": 0.0, "action": "Buy"}, {"time": 100.0, "action": "Buy"}]
    bt_trades = [
        {"action": "Buy", "size": 1, "entry_price": 100.0, "exit_price": 101.0, "entry_time_s": 0.0},
        {"action": "Buy", "size": 1, "entry_price": 110.0, "exit_price": 111.0, "entry_time_s": 100.0},
    ]
    live_trades = [{"opened_at": 5.0, "action": "Buy", "size": 1, "entry_price": 100.2, "exit_price": 101.2}]
    pairs = xv._build_session_pairs(bt_entries, bt_trades, live_trades, {0, 1}, {0})
    assert len(pairs) == 1


def test_build_session_pairs_clean_one_to_one():
    bt_entries = [{"time": 0.0, "action": "Buy"}, {"time": 100.0, "action": "Buy"}]
    bt_trades = [
        {"action": "Buy", "size": 1, "entry_price": 100.0, "exit_price": 101.0, "entry_time_s": 0.0},
        {"action": "Buy", "size": 1, "entry_price": 110.0, "exit_price": 111.0, "entry_time_s": 100.0},
    ]
    live_trades = [
        {"opened_at": 5.0, "action": "Buy", "size": 1, "entry_price": 100.2, "exit_price": 101.2},
        {"opened_at": 105.0, "action": "Buy", "size": 1, "entry_price": 110.2, "exit_price": 111.2},
    ]
    pairs = xv._build_session_pairs(bt_entries, bt_trades, live_trades, {0, 1}, {0, 1})
    assert len(pairs) == 2
    # nearest-by-time, each consumed once
    assert pairs[0]["live_trade"]["entry_price"] == 100.2
    assert pairs[1]["live_trade"]["entry_price"] == 110.2


def test_pnl_gap_not_fabricated():
    # F3 regression: pnl_gap must be NULL (None), never a fabricated -sum(bt_profit).
    pairs = [_pair("Buy", "Buy", 100.0 + i, 101.0 + i, 100.0 + i, 101.0 + i) for i in range(5)]
    acc = xv.accumulate_window([_session(xv.date(2026, 1, 1), pairs, [100, 101])], 4, 0.25, 180, True)
    assert acc["pnl_gap"] is None


# ═══════════════════════════════════════════════════════════════════════════════
# _load_seats cohort + real-schema contract (issue #501)
# ═══════════════════════════════════════════════════════════════════════════════
#
# #501: the default _load_seats query referenced COALESCE(sa.account_type, 'sim'),
# but sim_accounts has no account_type column on the prod (dora) schema — every
# default run crashed. The unit suite passed anyway because _FakeDB never validates
# columns ("verified-by-coincidence"). These tests replicate the real consumer's
# column contract against the dora schema snapshot so a fabricated/renamed column or
# a dangling alias FAILS here instead of in production.

_SCHEMA_SNAPSHOT = os.path.join(
    _HERE, "..", "..", "scripts", "__tests__", "fixtures", "dora_schema_snapshot.txt"
)


def _load_default_seats_sql():
    """Capture the default (all-seats) SQL string _load_seats emits."""
    import re

    class _Args0:
        strategy_id = None
        limit = None

    db = _FakeDB(rowcount=0)
    xv._load_seats(db, _Args0())
    assert len(db.calls) == 1, "default path must issue exactly one query"
    return re.sub(r"\s+", " ", db.calls[0][0]).strip()


def _schema_pairs():
    """(table, column) set from the authoritative dora schema snapshot."""
    pairs = set()
    with open(_SCHEMA_SNAPSHOT) as fh:
        for line in fh:
            parts = line.rstrip("\n").split("|")
            if len(parts) >= 2 and parts[0] and parts[1]:
                pairs.add((parts[0], parts[1]))
    return pairs


def test_load_seats_no_fabricated_account_type_column():
    # ISC-1: the fabricated column is gone and the JOIN that existed only for it
    # is dropped — no sim_accounts reference survives in the default cohort query.
    sql = _load_default_seats_sql().lower()
    assert "account_type" not in sql, f"sim_accounts.account_type must not return: {sql}"
    assert "sim_accounts" not in sql, f"sim_accounts JOIN existed only for the dead filter: {sql}"


def test_load_seats_scopes_to_bench_role():
    # ISC-2: cohort = promotion candidates (role='bench'), pending/verifying only.
    sql = _load_default_seats_sql().lower()
    assert "ls.role = 'bench'" in sql, f"cohort must be role='bench' (mirrors promote gate): {sql}"
    assert "ls.execution_status in ('pending','verifying')" in sql, sql


def test_load_seats_columns_exist_in_real_schema():
    # ISC-3 (verifier fidelity): every alias.column the query references must map to a
    # real (table, column) in the dora schema snapshot — no dangling alias, no
    # fabricated column. This is the check that would have caught #501 at test time.
    import re

    sql = _load_default_seats_sql()
    # Derive alias -> table from FROM/JOIN clauses, e.g. "FROM live_strategies ls".
    alias_map = {}
    for table, alias in re.findall(r"(?:FROM|JOIN)\s+(\w+)\s+(\w+)", sql, re.IGNORECASE):
        if alias.upper() not in ("ON", "WHERE"):
            alias_map[alias] = table

    schema = _schema_pairs()
    refs = set(re.findall(r"\b([a-zA-Z_]\w*)\.([a-zA-Z_]\w*)", sql))
    assert refs, "expected alias.column references in the query"
    for alias, column in refs:
        assert alias in alias_map, f"dangling alias '{alias}' not joined in query: {sql}"
        table = alias_map[alias]
        assert (table, column) in schema, (
            f"{table}.{column} (alias {alias}) is not a real column on the dora schema "
            f"snapshot — fabricated/renamed column would crash prod"
        )


def test_load_seats_strategy_id_path_unchanged():
    # ISC-4: an explicit --strategy-id verifies that one seat directly; it must not
    # gain the bench-role cohort filter or any sim_accounts reference.
    class _ArgsSid:
        strategy_id = 42
        limit = None

    db = _FakeDB(rowcount=0)
    xv._load_seats(db, _ArgsSid())
    sql = " ".join(db.calls[0][0].split()).lower()
    assert "ls.id = :sid" in sql, sql
    assert db.calls[0][1] == {"sid": 42}
    assert "role" not in sql and "sim_accounts" not in sql, sql


# ═══════════════════════════════════════════════════════════════════════════════
# No-ground-truth defer (issue #503)
# ═══════════════════════════════════════════════════════════════════════════════
#
# #503: a bench seat whose live_positions have no matched nt_executions yields zero
# live round-trips. The backtest still produces trades; before this fix every one
# became an unmatched-BT T0 (accumulate_window) -> decide_execution_verdict
# quarantined on t0>0. That mass-quarantines a fill-matching coverage gap (42 bench
# seats on dora) as if it were a fatal execution divergence. The contract is: no
# ground truth -> DEFER ('verifying'), never quarantine. verify_seat now loads ground
# truth FIRST and short-circuits to a benign defer before the backtest runs.


class _EmptyRoundtripDB:
    """execute() always returns zero rows — models a seat with no matched nt_executions."""

    def __init__(self):
        self.calls = []

    def execute(self, stmt, params=None):
        self.calls.append((str(stmt), params or {}))
        return _FakeResult(rowcount=1, rows=[])


def _seat(**overrides):
    seat = {
        "id": 5,
        "execution_status": "verifying",
        "winner_id": 1,
        "contract_size": 1,
        "strategy_type_id": 1,
        "instrument_id": 1,
        "parameters": {},
    }
    seat.update(overrides)
    return seat


class _ArgsDry(_Args):
    dry_run = True


def test_verify_seat_no_ground_truth_defers_not_quarantine():
    # The reported cohort: live_positions exist but no matched nt_executions -> the
    # roundtrip query returns []. verify_seat must DEFER ('verifying') with a benign
    # (non-error) reason and t0=0 — never quarantine — and must short-circuit BEFORE the
    # backtest (proven by is_error_defer being False: a reached-but-failed backtest would
    # set is_error_defer True via the outer except).
    db = _EmptyRoundtripDB()
    result = xv.verify_seat(db, _seat(), _ArgsDry(), slippage_eta=None)
    assert result["status"] == "verifying", result
    assert result["t0"] == 0
    assert result["is_error_defer"] is False
    assert "ground-truth" in result["reason"] or "coverage gap" in result["reason"], result["reason"]


def test_verify_seat_no_ground_truth_short_circuits_before_backtest():
    # Defense against the dead-code / wasted-backtest concern: the only DB call made for a
    # no-ground-truth seat is the nt_executions roundtrip load (dry_run suppresses the
    # persist UPDATE). If the backtest had run, far more would have happened.
    db = _EmptyRoundtripDB()
    xv.verify_seat(db, _seat(id=9), _ArgsDry(), slippage_eta=None)
    assert len(db.calls) == 1, f"expected only the roundtrip load, got {len(db.calls)} calls"
    # Assert on the real params dict, NOT the rendered SQL string: a sibling test
    # (test_live_risk) mocks sqlalchemy at import time, so under cross-file collection
    # `text(...)` is a MagicMock and str(stmt) would not contain 'nt_executions'. The
    # params dict is passed by _load_live_roundtrips and is pollution-immune; the
    # roundtrip load is the only query in this path keyed by sid+start.
    assert db.calls[0][1].get("sid") == 9, db.calls[0][1]
    assert "start" in db.calls[0][1], db.calls[0][1]


def test_no_ground_truth_path_distinct_from_real_t0_quarantine():
    # Sibling guarantee (preserves "a T0 never rides through"): the verdict logic STILL
    # quarantines a real per-trade T0 when ground truth EXISTS. This is the "fills exist and
    # diverge" branch the issue contrasts against the no-ground-truth defer — unchanged by
    # the fix. A wrong-action matched pair (ground truth present) must quarantine.
    bt, live = _pair("Buy", "Sell", 100.0, 101.0, 100.0, 101.0)
    acc = xv.accumulate_window([_session(xv.date(2026, 1, 1), [(bt, live)], [100, 101])], 4, 0.25, 180, True)
    status, reason = xv.decide_execution_verdict(
        acc["t0"], acc["t1"], acc["t2"], acc["matched"], acc["regimes"],
        acc["sessions"], acc["roll_intersected"], acc["pnl_gap"], 1, 0.90, 1, 1,
    )
    assert acc["matched"] == 1
    assert status == "quarantined", reason


# ═══════════════════════════════════════════════════════════════════════════════
# Side-vocabulary normalization (issue #505)
# ═══════════════════════════════════════════════════════════════════════════════
#
# #505: nt_executions.side is recorded as Long/Short on the prod schema, but the
# scorer derived a Buy/Sell action from position quantity and filtered fills with a
# raw `==`. "Long" != "Buy" dropped every fill -> entry & exit both None -> every
# round-trip uncomputable -> P2 produced zero verdicts. _norm_side collapses both
# vocabularies onto the buy/sell axis so the open/close legs are actually found.


def test_norm_side_collapses_vocabularies():
    assert xv._norm_side("Long") == "buy"
    assert xv._norm_side("long") == "buy"
    assert xv._norm_side("Buy") == "buy"
    assert xv._norm_side("Short") == "sell"
    assert xv._norm_side("sell") == "sell"
    assert xv._norm_side("B") == "buy"
    assert xv._norm_side("S") == "sell"
    # unknown / None pass through fail-safe (won't match either leg -> None -> DEFER)
    assert xv._norm_side(None) == ""
    assert xv._norm_side("garbage") == "garbage"


class _RoundtripDB:
    """Returns a fixed fill rowset for the _load_live_roundtrips SELECT."""

    def __init__(self, rows):
        self._rows = rows

    def execute(self, stmt, params=None):
        return _FakeResult(rows=self._rows)


def _fill(position_id, position_quantity, opened_at, closed_at, side, price, qty=1):
    return {
        "position_id": position_id,
        "position_quantity": position_quantity,
        "opened_at": opened_at,
        "closed_at": closed_at,
        "nt_time": opened_at,
        "side": side,
        "price": price,
        "fill_quantity": qty,
    }


def test_load_roundtrips_computable_with_long_short_sides_long_position():
    # Long position (+1): entry leg recorded "Long" (==buy), exit leg "Short" (==sell).
    # Before #505 both were dropped (compared to Buy/Sell) -> uncomputable. Now computable.
    o = xv.datetime(2026, 6, 3, 16, 51, 5)
    c = xv.datetime(2026, 6, 3, 16, 53, 8)
    rows = [
        _fill(3158, 1, o, c, "Long", 100.0),
        _fill(3158, 1, o, c, "Short", 101.0),
    ]
    trades = xv._load_live_roundtrips(_RoundtripDB(rows), 1, xv.date(2026, 6, 1))
    assert len(trades) == 1
    t = trades[0]
    assert t["uncomputable"] is False, t
    assert t["action"] == "Buy"            # action vocab unchanged (consumed by classify_trade_tier)
    assert t["entry_price"] == 100.0       # open leg = Long
    assert t["exit_price"] == 101.0        # close leg = Short


def test_load_roundtrips_computable_with_long_short_sides_short_position():
    # Short position (-1): entry leg "Short" (==sell), exit leg "Long" (==buy).
    o = xv.datetime(2026, 6, 3, 16, 51, 5)
    c = xv.datetime(2026, 6, 3, 16, 53, 8)
    rows = [
        _fill(3158, -1, o, c, "Short", 7574.75),
        _fill(3158, -1, o, c, "Long", 7574.0),
    ]
    trades = xv._load_live_roundtrips(_RoundtripDB(rows), 1, xv.date(2026, 6, 1))
    assert len(trades) == 1
    t = trades[0]
    assert t["uncomputable"] is False, t
    assert t["action"] == "Sell"
    assert t["entry_price"] == 7574.75     # open leg of a short = Short
    assert t["exit_price"] == 7574.0       # close leg of a short = Long


def test_load_roundtrips_single_leg_still_uncomputable():
    # Only the close leg linked (the #505 Bug A residue): side-vocab fix alone can't
    # compute a round-trip -> still uncomputable (correctly DEFERS until the linker runs).
    o = xv.datetime(2026, 6, 3, 16, 51, 5)
    c = xv.datetime(2026, 6, 3, 16, 53, 8)
    rows = [_fill(3158, -1, o, c, "Long", 7574.0)]  # only exit leg of a short
    trades = xv._load_live_roundtrips(_RoundtripDB(rows), 1, xv.date(2026, 6, 1))
    assert len(trades) == 1
    assert trades[0]["uncomputable"] is True


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
