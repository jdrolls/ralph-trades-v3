"""Unit tests for scripts/update_prop_farm_balances.py.

Covers issues #200 and #201:
  - Freshness windows (RTH 30m, off-hours 2h)
  - Snapshot staleness detection (None and old timestamps)
  - Breach detection against firm-config trailing-DD and DLL floors
  - Sanity-guard rails (separate from breach detection)
  - Auto-blown disable cascade vs refuse-on-open-positions

All DB and Telegram I/O is stubbed; this is a pure-logic test of the
critical branches.
"""

from __future__ import annotations

import datetime as dt
import importlib
import os
import sys
from decimal import Decimal
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest
from contextlib import contextmanager


# ---------------------------------------------------------------------------
# Module stubbing — `update_prop_farm_balances.py` imports get_db at module
# top; that pulls in the full SQLAlchemy stack. Stub it before import so the
# test runs without a database. Mirrors the pattern in test_live_risk.py.
# ---------------------------------------------------------------------------

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_SCRIPTS_DIR = os.path.join(_REPO_ROOT, "scripts")
_STUBBED_MODULE_NAMES = (
    "src.database",
    "src.database.connection",
    "requests",
    "sqlalchemy",
)
_SCRIPT_MODULE_NAMES = (
    "update_prop_farm_balances",
    "scripts.update_prop_farm_balances",
)
_MISSING_MODULE = object()


def _install_stub_modules() -> None:
    # Drop any sibling MagicMock pollution of src.config — see candidate
    # gotcha "Sibling pytest sys.modules pollution". We need the real
    # firm_configs to be importable when the script lazily imports it.
    for mod in _STUBBED_MODULE_NAMES:
        stub = ModuleType(mod)
        if mod == "src.database.connection":
            stub.get_db = MagicMock()  # tests inject a fake session
        if mod == "requests":
            stub.post = MagicMock()
        if mod == "sqlalchemy":
            # `text(...)` is used at module top to build SQL fragments; the
            # tests don't execute against a real DB, so a MagicMock factory
            # is sufficient — every call returns a fresh Mock that is
            # never inspected.
            stub.text = MagicMock(side_effect=lambda s: MagicMock(_sql=s))
        sys.modules[mod] = stub


def _restore_modules(saved_modules: dict[str, object]) -> None:
    """Restore each entry exactly, including entries absent before the fixture."""
    for module_name, previous_module in saved_modules.items():
        if previous_module is _MISSING_MODULE:
            sys.modules.pop(module_name, None)
        else:
            sys.modules[module_name] = previous_module


@pytest.fixture(scope="module")
def upfb():
    """Import scripts/update_prop_farm_balances under isolated module stubs."""
    module_names = _STUBBED_MODULE_NAMES + _SCRIPT_MODULE_NAMES
    saved_modules = {
        module_name: sys.modules.get(module_name, _MISSING_MODULE)
        for module_name in module_names
    }
    saved_sys_path = list(sys.path)

    try:
        sys.path.insert(0, _SCRIPTS_DIR)
        _install_stub_modules()
        # Do not reload a pre-existing real module against fake dependencies:
        # import a fresh fixture-local copy, then restore its prior binding.
        for module_name in _SCRIPT_MODULE_NAMES:
            sys.modules.pop(module_name, None)
        mod = importlib.import_module("update_prop_farm_balances")
        yield mod
    finally:
        _restore_modules(saved_modules)
        # The imported script also adds engine/ to sys.path, so restore the
        # complete pre-fixture list rather than removing only scripts/.
        sys.path[:] = saved_sys_path


def test_main_no_accounts_is_routine_silent(upfb, monkeypatch):
    sent = []

    @contextmanager
    def fake_db():
        yield object()

    monkeypatch.setattr(upfb, "parse_args", lambda: SimpleNamespace(dry_run=False, no_telegram=False))
    monkeypatch.setattr(upfb, "get_db", fake_db)
    monkeypatch.setattr(upfb, "fetch_accounts", lambda session: [])
    monkeypatch.setattr(upfb, "send_telegram", lambda msg, no: sent.append(msg))

    assert upfb.main() == 0
    assert sent == []


def test_fetch_accounts_attended_filter_is_bound_and_sql_scoped(upfb):
    session = MagicMock()
    session.execute.return_value.fetchall.return_value = []
    assert upfb.fetch_accounts(session, account_id=55) == []
    statement, params = session.execute.call_args.args
    assert "pfa.id = :account_id" in statement._sql
    assert params == {"account_id": 55}


def test_main_fetch_failure_stays_loud(upfb, monkeypatch):
    sent = []

    @contextmanager
    def fake_db():
        yield object()

    def fail_fetch(session):
        raise RuntimeError("fixture fetch failed")

    monkeypatch.setattr(upfb, "parse_args", lambda: SimpleNamespace(dry_run=False, no_telegram=False))
    monkeypatch.setattr(upfb, "get_db", fake_db)
    monkeypatch.setattr(upfb, "fetch_accounts", fail_fetch)
    monkeypatch.setattr(upfb, "send_telegram", lambda msg, no: sent.append(msg))

    assert upfb.main() == 1
    assert len(sent) == 1
    assert "FAILED" in sent[0]


# ---------------------------------------------------------------------------
# is_rth — boundary checks
# ---------------------------------------------------------------------------

def test_is_rth_weekday_inside_window(upfb):
    # Tuesday 2026-05-12 17:00 UTC ≈ 13:00 ET — squarely RTH
    now = dt.datetime(2026, 5, 12, 17, 0, tzinfo=dt.timezone.utc)
    assert upfb.is_rth(now) is True


def test_is_rth_weekday_before_open(upfb):
    # Tuesday 13:00 UTC — 30 min before window
    now = dt.datetime(2026, 5, 12, 13, 0, tzinfo=dt.timezone.utc)
    assert upfb.is_rth(now) is False


def test_is_rth_weekday_at_open(upfb):
    # Tuesday 13:30 UTC — exact open boundary
    now = dt.datetime(2026, 5, 12, 13, 30, tzinfo=dt.timezone.utc)
    assert upfb.is_rth(now) is True


def test_is_rth_weekday_at_close(upfb):
    # Tuesday 21:00 UTC — exact close boundary
    now = dt.datetime(2026, 5, 12, 21, 0, tzinfo=dt.timezone.utc)
    assert upfb.is_rth(now) is True


def test_is_rth_saturday(upfb):
    # Saturday — never RTH
    now = dt.datetime(2026, 5, 16, 17, 0, tzinfo=dt.timezone.utc)
    assert upfb.is_rth(now) is False


def test_freshness_window_rth_vs_offhours(upfb):
    rth_now = dt.datetime(2026, 5, 12, 17, 0, tzinfo=dt.timezone.utc)
    off_now = dt.datetime(2026, 5, 12, 4, 0, tzinfo=dt.timezone.utc)
    assert upfb.freshness_window_seconds(rth_now) == 30 * 60
    assert upfb.freshness_window_seconds(off_now) == 2 * 60 * 60


# ---------------------------------------------------------------------------
# snapshot_is_fresh
# ---------------------------------------------------------------------------

def test_snapshot_is_fresh_none_returns_false(upfb):
    now = dt.datetime(2026, 5, 12, 17, 0, tzinfo=dt.timezone.utc)
    fresh, age = upfb.snapshot_is_fresh(None, now)
    assert fresh is False
    assert age is None


def test_snapshot_is_fresh_recent_within_rth_window(upfb):
    now = dt.datetime(2026, 5, 12, 17, 0, tzinfo=dt.timezone.utc)
    obs = now - dt.timedelta(minutes=10)
    fresh, age = upfb.snapshot_is_fresh(obs, now)
    assert fresh is True
    assert age == 10 * 60


def test_snapshot_is_fresh_stale_in_rth(upfb):
    now = dt.datetime(2026, 5, 12, 17, 0, tzinfo=dt.timezone.utc)
    obs = now - dt.timedelta(minutes=45)  # > 30 min RTH window
    fresh, age = upfb.snapshot_is_fresh(obs, now)
    assert fresh is False
    assert age == 45 * 60


def test_snapshot_is_fresh_offhours_relaxed_window(upfb):
    # Saturday 17:00 UTC — off-hours; 90-min-old snapshot is still fresh.
    now = dt.datetime(2026, 5, 16, 17, 0, tzinfo=dt.timezone.utc)
    obs = now - dt.timedelta(minutes=90)
    fresh, age = upfb.snapshot_is_fresh(obs, now)
    assert fresh is True
    assert age == 90 * 60


def test_snapshot_is_fresh_offhours_too_old(upfb):
    now = dt.datetime(2026, 5, 16, 17, 0, tzinfo=dt.timezone.utc)
    obs = now - dt.timedelta(hours=3)  # > 2h off-hours window
    fresh, age = upfb.snapshot_is_fresh(obs, now)
    assert fresh is False


def test_snapshot_is_fresh_naive_datetime_treated_as_utc(upfb):
    """psycopg2 may return TIMESTAMP WITH TIME ZONE as tz-naive in some
    code paths; the helper must handle that without raising."""
    now = dt.datetime(2026, 5, 12, 17, 0, tzinfo=dt.timezone.utc)
    obs_naive = (now - dt.timedelta(minutes=5)).replace(tzinfo=None)
    fresh, _age = upfb.snapshot_is_fresh(obs_naive, now)
    assert fresh is True


# ---------------------------------------------------------------------------
# detect_breach — #398: trailing-aware, lock-capped, NO static DLL floor.
# Exercises real firm_configs / apex values.
# ---------------------------------------------------------------------------

def test_detect_breach_apex_50k_above_floor_no_hwm(upfb):
    # Apex 50K: trailing_drawdown=2000, lock_drawdown_after=0 (never lock).
    # No HWM → floor = account_size - trailing = 48000. 49500 is above it.
    breached, reason = upfb.detect_breach("apex", 50000, Decimal("49500"))
    assert breached is False
    assert reason is None


def test_detect_breach_apex_50k_no_dll_floor_at_49000(upfb):
    # REGRESSION for #397/#398: Apex has NO daily loss limit. The OLD code
    # blew at the bogus DLL floor of $49,000 (50000 - 1000). $48,500 sits
    # below the old DLL floor but ABOVE the real trailing floor ($48,000) →
    # must NOT breach now. This is the exact false-blow that pulled
    # APEX2573690000055 offline for ~17h.
    breached, reason = upfb.detect_breach("apex", 50000, Decimal("48500"))
    assert breached is False, (
        "Apex must NOT auto-blow above its trailing floor; a DLL floor here "
        "is the #397/#398 false-blow bug."
    )
    assert reason is None


def test_detect_breach_apex_50k_below_trailing_floor(upfb):
    # 47000 < trailing floor 48000 — genuine breach. Reason carries the math.
    breached, reason = upfb.detect_breach("apex", 50000, Decimal("47000"))
    assert breached is True
    assert "trailing-DD floor" in reason
    assert "HWM" in reason


def test_detect_breach_trailing_floor_rises_with_hwm(upfb):
    # Apex 50K, never-lock: with HWM $52,000 the trailing floor rises to
    # 52000 - 2000 = $50,000. A $49,500 balance now BREACHES even though it
    # is above the at-start floor ($48,000). Confirms HWM-trailing.
    breached, reason = upfb.detect_breach(
        "apex", 50000, Decimal("49500"), high_water_mark=Decimal("52000")
    )
    assert breached is True
    assert "$50,000.00" in reason  # floor


def test_apex_intraday_uses_historical_equity_peak_and_current_equity(upfb, monkeypatch):
    # Production #55: cash stayed below equity. The intraday trail must use
    # the $51,985.84 equity peak and breach at $49,735.84 equity, while cash
    # ($49,532.30) remains the persisted current balance.
    row = {
        "firm": "Apex",
        "status": " Eval ",
        "apex_trail_type": " Intraday ",
        "account_size": 50000,
        "snap_net_liquidation": Decimal("49735.84"),
        "historical_net_liquidation_peak": Decimal("51985.84"),
    }
    breach_balance, hwm = upfb.balance_and_hwm_for_snapshot(row, Decimal("49532.30"))
    assert breach_balance == Decimal("49735.84")
    assert hwm == Decimal("51985.84")
    # Keep this regression independent from optional engine imports (pandas).
    monkeypatch.setattr(upfb, "get_firm_drawdown_floor", lambda _firm, _size, peak: peak - Decimal("2000"))
    breached, reason = upfb.detect_breach("apex", 50000, breach_balance, hwm)
    assert breached is True
    assert "$49,985.84" in reason


@pytest.mark.parametrize("missing", ["snap_net_liquidation", "historical_net_liquidation_peak"])
def test_apex_intraday_missing_equity_evidence_defers_breach(upfb, missing):
    row = {
        "firm": "apex", "status": "eval", "apex_trail_type": "intraday",
        "account_size": 50000,
        "snap_net_liquidation": Decimal("47000"),
        "historical_net_liquidation_peak": Decimal("52000"),
    }
    row[missing] = None
    assert upfb.balance_and_hwm_for_snapshot(row, Decimal("47000")) == (None, None)


def test_apex_eod_keeps_cash_as_high_water_mark(upfb):
    row = {
        "firm": "apex", "apex_trail_type": "eod",
        "snap_net_liquidation": Decimal("52000"),
        "historical_net_liquidation_peak": Decimal("55000"),
    }
    assert upfb.balance_and_hwm_for_snapshot(row, Decimal("51000")) == (
        Decimal("51000"), Decimal("51000"),
    )


def test_apex_intraday_hwm_preserves_persisted_peak_if_archive_is_incomplete(upfb):
    row = {
        "firm": "apex", "status": "eval", "apex_trail_type": "intraday",
        "account_size": 50000,
        "snap_net_liquidation": Decimal("51000"),
        "historical_net_liquidation_peak": Decimal("51985.84"),
        "high_water_mark": Decimal("52500"),
    }
    assert upfb.balance_and_hwm_for_snapshot(row, Decimal("50000")) == (
        Decimal("51000"), Decimal("52500"),
    )


def test_apex_intraday_implausible_history_cannot_mark_account_blown(upfb):
    row = {
        "firm": "apex", "status": "eval", "apex_trail_type": "intraday",
        "account_size": 50000,
        "snap_net_liquidation": Decimal("50000"),
        "historical_net_liquidation_peak": Decimal("65000"),
    }
    assert upfb.balance_and_hwm_for_snapshot(row, Decimal("50000")) == (None, None)


@pytest.mark.parametrize("stored_hwm", [None, Decimal("0")])
def test_apex_intraday_uninitialized_hwm_does_not_hide_breach(upfb, stored_hwm):
    row = {
        "firm": "apex", "status": "eval", "apex_trail_type": "intraday",
        "account_size": 50000, "high_water_mark": stored_hwm,
        "snap_net_liquidation": Decimal("49735.84"),
        "historical_net_liquidation_peak": Decimal("51985.84"),
    }
    assert upfb.balance_and_hwm_for_snapshot(row, Decimal("49532.30")) == (
        Decimal("49735.84"), Decimal("51985.84"),
    )


def test_apex_intraday_150k_peak_above_old_fixed_cap(upfb):
    row = {
        "firm": "apex", "status": "eval", "apex_trail_type": "intraday",
        "account_size": 150000, "high_water_mark": Decimal("150000"),
        "snap_net_liquidation": Decimal("161000"),
        "historical_net_liquidation_peak": Decimal("161000"),
    }
    assert upfb.balance_and_hwm_for_snapshot(row, Decimal("160500")) == (
        Decimal("161000"), Decimal("161000"),
    )


def test_apex_intraday_150k_downward_outlier_cannot_mark_blown(upfb):
    row = {
        "firm": "apex", "status": "eval", "apex_trail_type": "intraday",
        "account_size": 150000, "high_water_mark": Decimal("150000"),
        "snap_net_liquidation": Decimal("139000"),
        "historical_net_liquidation_peak": Decimal("150000"),
    }
    assert upfb.balance_and_hwm_for_snapshot(row, Decimal("139000")) == (None, None)


def test_apex_intraday_pa_does_not_use_eval_only_equity_trail(upfb):
    row = {
        "firm": "apex", "status": "pa_active", "apex_trail_type": "intraday",
        "snap_net_liquidation": Decimal("53000"),
        "historical_net_liquidation_peak": Decimal("55000"),
    }
    assert upfb.balance_and_hwm_for_snapshot(row, Decimal("52000")) == (
        Decimal("52000"), Decimal("52000"),
    )


def test_detect_breach_bulenox_floor_locks_at_50100(upfb):
    # Bulenox 50K: trailing_drawdown=2500, lock_drawdown_after=100.
    # Even with a very high HWM the floor LOCKS at account_size+100 = $50,100
    # (it does NOT trail to HWM-2500). So $50,200 survives, $50,000 breaches.
    breached_above, _ = upfb.detect_breach(
        "bulenox", 50000, Decimal("50200"), high_water_mark=Decimal("60000")
    )
    assert breached_above is False, "above locked floor $50,100 → survive"

    breached_below, reason = upfb.detect_breach(
        "bulenox", 50000, Decimal("50000"), high_water_mark=Decimal("60000")
    )
    assert breached_below is True, "below locked floor $50,100 → breach"
    assert "$50,100.00" in reason


def test_detect_breach_missing_hwm_uses_loosest_floor(upfb):
    # Missing HWM must never tighten the floor: Apex 50K floor falls back to
    # account_size - trailing = $48,000, the loosest possible value.
    breached, _ = upfb.detect_breach("apex", 50000, Decimal("48100"), high_water_mark=None)
    assert breached is False
    breached2, _ = upfb.detect_breach("apex", 50000, Decimal("47900"), high_water_mark=None)
    assert breached2 is True


def test_detect_breach_epsilon_guards_floor_equality(upfb):
    # Balance exactly at the floor must NOT breach (epsilon guard) — avoids a
    # rounding-noise irreversible disable.
    breached, _ = upfb.detect_breach("apex", 50000, Decimal("48000.00"))
    assert breached is False


def test_detect_breach_unknown_firm_no_breach(upfb):
    """Unknown firm → return (False, None) instead of raising — safer fallback."""
    breached, reason = upfb.detect_breach("does_not_exist", 50000, Decimal("1.00"))
    assert breached is False
    assert reason is None


# ---------------------------------------------------------------------------
# #839 (H5) — unknown firm/size is DETECTED (alarmed), not silently exempt
# ---------------------------------------------------------------------------

def test_firm_breach_floor_known_true_for_mapped_firm(upfb):
    assert upfb.firm_breach_floor_known("apex", 50000) is True
    assert upfb.firm_breach_floor_known("bulenox", 50000) is True


def test_firm_breach_floor_known_false_for_unknown_firm(upfb):
    # A typo'd firm ('apx') or unmapped size must be reported as UNKNOWN so the
    # main loop alarms instead of silently exempting the row from auto-blow.
    assert upfb.firm_breach_floor_known("apx", 50000) is False
    assert upfb.firm_breach_floor_known("does_not_exist", 50000) is False
    assert upfb.firm_breach_floor_known("goat", 25000) is False  # size unmapped


def test_alarm_unknown_firm_exempt_sends_loud_alert(upfb, monkeypatch):
    # The alarm fires a 🚨 Telegram distinct from the routine skip/unmeasurable
    # tokens, naming the firm/size so a typo is diagnosable.
    sent: list[str] = []
    monkeypatch.setattr(upfb, "send_telegram", lambda m, no: sent.append(m))
    args = SimpleNamespace(dry_run=False, no_telegram=False)
    row = {"id": 77, "account_name": "TYPO-ACCT", "firm": "apx", "account_size": 50000}

    upfb.alarm_unknown_firm_exempt(row, args)
    assert len(sent) == 1
    assert "UNKNOWN" in sent[0]
    assert "apx" in sent[0]
    assert "EXEMPT from auto-blow" in sent[0]


# ---------------------------------------------------------------------------
# apply_safety_guards
# ---------------------------------------------------------------------------

def test_apply_safety_guards_normal_balance(upfb):
    row = {"account_size": 50000}
    ok, reason = upfb.apply_safety_guards(row, Decimal("49500"))
    assert ok is True
    assert reason is None


def test_apply_safety_guards_above_ceiling(upfb):
    row = {"account_size": 50000}
    ok, reason = upfb.apply_safety_guards(row, Decimal("65000"))  # > 50K + 10K
    assert ok is False
    assert "ceiling" in reason


def test_apply_safety_guards_below_floor(upfb):
    row = {"account_size": 50000}
    ok, reason = upfb.apply_safety_guards(row, Decimal("35000"))  # < 50K - 10K
    assert ok is False
    assert "floor" in reason


# ---------------------------------------------------------------------------
# handle_breach — refuse-on-open-positions vs disable cascade
# ---------------------------------------------------------------------------

def _stub_session_for_strategies(open_counts: list[int], enabled: list[bool] | None = None):
    """Fake session.execute() that returns a list of strategy rows.

    open_counts: per-strategy open_position count (parallel to enabled).
    enabled: per-strategy is_enabled flag; defaults to all True.
    """
    if enabled is None:
        enabled = [True] * len(open_counts)
    rows = []
    for i, (n, en) in enumerate(zip(open_counts, enabled), start=1):
        m = MagicMock()
        m._mapping = {"id": 100 + i, "is_enabled": en, "open_positions": n}
        rows.append(m)
    fake_result = MagicMock()
    fake_result.fetchall.return_value = rows
    sess = MagicMock()
    sess.execute.return_value = fake_result
    return sess


def test_handle_breach_refuses_on_open_positions(upfb, monkeypatch):
    # #839 (H5): open position present → account status NOT flipped (refused),
    # BUT the FLAT seats on the breached master are disabled NOW to stop new
    # copies into a dead account. Only the open-position seat is deferred.
    # ids: 101 (open=1, deferred), 102 (open=0/flat, disabled).
    sess = _stub_session_for_strategies([1, 0])
    sent: list[str] = []
    monkeypatch.setattr(upfb, "send_telegram", lambda m, no: sent.append(m))
    monkeypatch.setattr(upfb, "mark_account_blown", MagicMock())
    disabled_calls: list[int] = []
    monkeypatch.setattr(upfb, "disable_strategy", lambda s, sid: disabled_calls.append(sid))
    args = SimpleNamespace(dry_run=False, no_telegram=False)

    row = {
        "id": 99,
        "account_name": "TEST-OPEN",
        "firm": "apex",
        "sim_account_id": 26,
    }
    outcome, disabled = upfb.handle_breach(sess, row, Decimal("47000"), "test-breach", args)
    assert outcome == "refused_open"
    # Account NOT flipped to blown (gotcha #83 defers while a position is open).
    assert upfb.mark_account_blown.call_count == 0
    # Flat seat 102 disabled now; open seat 101 NEVER disabled (gotcha #83).
    assert disabled == [102]
    assert disabled_calls == [102]
    assert 101 not in disabled_calls
    assert any("AUTO-BLOWN REFUSED" in m for m in sent)
    assert any("flat seats disabled" in m for m in sent)


def test_handle_breach_refuse_all_open_disables_nothing(upfb, monkeypatch):
    # #839 (H5): every seat on the master has an open position → nothing is
    # safe to disable (gotcha #83); refuse with no disables, defer all.
    sess = _stub_session_for_strategies([1, 2])
    sent: list[str] = []
    monkeypatch.setattr(upfb, "send_telegram", lambda m, no: sent.append(m))
    monkeypatch.setattr(upfb, "mark_account_blown", MagicMock())
    disabled_calls: list[int] = []
    monkeypatch.setattr(upfb, "disable_strategy", lambda s, sid: disabled_calls.append(sid))
    args = SimpleNamespace(dry_run=False, no_telegram=False)

    row = {
        "id": 99, "account_name": "TEST-ALL-OPEN", "firm": "apex", "sim_account_id": 26,
    }
    outcome, disabled = upfb.handle_breach(sess, row, Decimal("47000"), "test-breach", args)
    assert outcome == "refused_open"
    assert disabled == []
    assert disabled_calls == []
    assert upfb.mark_account_blown.call_count == 0
    assert any("no flat seats to disable" in m for m in sent)


def test_handle_breach_refuse_dry_run_no_disable_writes(upfb, monkeypatch):
    # #839 (H5): dry-run reports the flat seats it WOULD disable but issues no
    # disable_strategy writes.
    sess = _stub_session_for_strategies([1, 0])
    sent: list[str] = []
    monkeypatch.setattr(upfb, "send_telegram", lambda m, no: sent.append(m))
    monkeypatch.setattr(upfb, "mark_account_blown", MagicMock())
    disabled_calls: list[int] = []
    monkeypatch.setattr(upfb, "disable_strategy", lambda s, sid: disabled_calls.append(sid))
    args = SimpleNamespace(dry_run=True, no_telegram=False)

    row = {
        "id": 99, "account_name": "TEST-DRY", "firm": "apex", "sim_account_id": 26,
    }
    outcome, disabled = upfb.handle_breach(sess, row, Decimal("47000"), "test-breach", args)
    assert outcome == "refused_open"
    assert disabled == [102]        # reported as would-disable
    assert disabled_calls == []     # but no actual write in dry-run


def test_handle_breach_disables_clean_strategies(upfb, monkeypatch):
    # No open positions, two enabled strategies → both disabled.
    sess = _stub_session_for_strategies([0, 0], enabled=[True, True])
    sent: list[str] = []
    monkeypatch.setattr(upfb, "send_telegram", lambda m, no: sent.append(m))

    blown_calls = []
    disabled_calls = []
    monkeypatch.setattr(upfb, "mark_account_blown", lambda s, aid, b: blown_calls.append((aid, b)))
    monkeypatch.setattr(upfb, "disable_strategy", lambda s, sid: disabled_calls.append(sid))
    args = SimpleNamespace(dry_run=False, no_telegram=False)

    row = {
        "id": 99,
        "account_name": "TEST-CLEAN",
        "firm": "apex",
        "sim_account_id": 26,
    }
    outcome, disabled = upfb.handle_breach(sess, row, Decimal("46000"), "test-breach", args)
    assert outcome == "blown"
    assert sorted(disabled) == [101, 102]
    assert blown_calls == [(99, Decimal("46000"))]
    assert sorted(disabled_calls) == [101, 102]
    assert any("ACCOUNT BLOWN" in m for m in sent)
    assert any("strategies disabled: 101, 102" in m for m in sent)


def test_handle_breach_pa_account_no_sim_master(upfb, monkeypatch):
    # PA account without sim master → blown, no strategies disabled, alert
    # body says "no sim master attached".
    sess = MagicMock()  # won't be queried since sim_account_id=None short-circuits
    sent: list[str] = []
    monkeypatch.setattr(upfb, "send_telegram", lambda m, no: sent.append(m))
    monkeypatch.setattr(upfb, "mark_account_blown", MagicMock())
    monkeypatch.setattr(upfb, "disable_strategy", MagicMock())
    args = SimpleNamespace(dry_run=False, no_telegram=False)

    row = {
        "id": 99,
        "account_name": "BX-M103090052061",
        "firm": "bulenox",
        "sim_account_id": None,
    }
    outcome, disabled = upfb.handle_breach(sess, row, Decimal("46000"), "test-breach", args)
    assert outcome == "blown"
    assert disabled == []
    assert upfb.mark_account_blown.call_count == 1
    assert upfb.disable_strategy.call_count == 0
    assert any("no sim master attached" in m for m in sent)


def test_handle_breach_dry_run_does_not_write(upfb, monkeypatch):
    sess = _stub_session_for_strategies([0, 0], enabled=[True, False])
    sent: list[str] = []
    monkeypatch.setattr(upfb, "send_telegram", lambda m, no: sent.append(m))
    monkeypatch.setattr(upfb, "mark_account_blown", MagicMock())
    monkeypatch.setattr(upfb, "disable_strategy", MagicMock())
    args = SimpleNamespace(dry_run=True, no_telegram=False)

    row = {
        "id": 99,
        "account_name": "TEST-DRY",
        "firm": "apex",
        "sim_account_id": 26,
    }
    outcome, disabled = upfb.handle_breach(sess, row, Decimal("46000"), "test-breach", args)
    assert outcome == "blown"
    # Only the enabled one is reported; dry run still writes nothing.
    assert disabled == [101]
    assert upfb.mark_account_blown.call_count == 0
    assert upfb.disable_strategy.call_count == 0
    assert any("DRY-RUN" in m and "ACCOUNT BLOWN" in m for m in sent)


# ---------------------------------------------------------------------------
# #576 — NULL-balance backstop: ALARM-ONLY (no auto-seed — Forge HIGH-1)
# ---------------------------------------------------------------------------

def _null_balance_row(**overrides) -> dict:
    row = {
        "id": 30,
        "account_name": "APEX2573690000057",
        "firm": "apex",
        "account_size": 50000,
        "current_balance": None,
        "high_water_mark": None,
        "sim_account_id": 70,
        "status": "eval",
        "snap_observed_at": None,
        "snap_cash_value": None,
    }
    row.update(overrides)
    return row


def test_alarm_unmeasurable_never_writes(upfb, monkeypatch):
    # Forge HIGH-1: a feedless NULL-balance account may be dead/blown firm-side
    # (auto-blow needs a fresh snapshot, so it can never fire for it) — writing
    # account_size would invent balance telemetry. The backstop must be
    # ALARM-ONLY.
    updates: list = []
    telegrams: list[str] = []
    monkeypatch.setattr(
        upfb, "update_balance_in_db",
        lambda s, account_id, new_balance: updates.append((account_id, new_balance)),
    )
    monkeypatch.setattr(upfb, "send_telegram", lambda msg, no_tg: telegrams.append(msg))
    args = SimpleNamespace(dry_run=False, no_telegram=False)

    upfb.alarm_unmeasurable_account(_null_balance_row(), "no NT snapshot found", args)

    assert updates == []  # NEVER writes
    assert len(telegrams) == 1
    # Distinct, escalated alert — NOT the routine ⚠️ [SKIP-STALE] noise.
    assert "🚨" in telegrams[0]
    assert "UNMEASURABLE" in telegrams[0]
    assert "#576" in telegrams[0]
    assert "APEX2573690000057" in telegrams[0]
    assert "no NT snapshot found" in telegrams[0]
    assert "NOT auto-seeded" in telegrams[0]
    assert "not vetoed by missing balance alone" in telegrams[0]
    assert "Positive configured per-seat DLL" in telegrams[0]
    assert "authorization, lifecycle, session/position, and broker controls" in telegrams[0]
    assert "soft-block" not in telegrams[0]


def test_alarm_unmeasurable_logs_error_level(upfb, monkeypatch, caplog):
    import logging as _logging
    monkeypatch.setattr(upfb, "send_telegram", lambda msg, no_tg: None)
    caplog.set_level(_logging.ERROR, logger=upfb.logger.name)
    args = SimpleNamespace(dry_run=False, no_telegram=True)

    upfb.alarm_unmeasurable_account(_null_balance_row(), "no NT snapshot found", args)

    assert "NULL-BALANCE-UNMEASURABLE" in caplog.text
    assert "🚨" in caplog.text


def test_main_alarms_null_balance_row_and_does_not_commit(upfb, monkeypatch):
    """End-to-end wiring through main(): the exact row-30 shape (NULL balance,
    zero nt_account_snapshots rows) must be 🚨-alarmed, NOT written, NOT
    committed — and must not be silently skipped as on 2026-06-11."""
    import contextlib

    session = MagicMock()
    telegrams: list[str] = []
    updates: list = []

    @contextlib.contextmanager
    def fake_get_db():
        yield session

    monkeypatch.setattr(upfb, "get_db", fake_get_db)
    monkeypatch.setattr(upfb, "fetch_accounts", lambda s: [_null_balance_row()])
    monkeypatch.setattr(
        upfb, "update_balance_in_db",
        lambda s, account_id, new_balance: updates.append((account_id, new_balance)),
    )
    monkeypatch.setattr(upfb, "send_telegram", lambda msg, no_tg: telegrams.append(msg))
    monkeypatch.setattr(sys, "argv", ["update_prop_farm_balances.py"])

    rc = upfb.main()

    assert rc == 0
    assert updates == []
    session.commit.assert_not_called()
    assert any("UNMEASURABLE" in m and "🚨" in m for m in telegrams)


def test_main_null_balance_sanity_rejected_snapshot_alarms(upfb, monkeypatch):
    """SFH finding 3: NULL-balance row whose FRESH snapshot fails the sanity
    rails (e.g. NT garbage CashValue at provisioning) is still unmeasurable —
    must take the 🚨 alarm path, not the routine ⚠️ skip."""
    import contextlib
    import datetime as _dt

    session = MagicMock()
    telegrams: list[str] = []
    updates: list = []

    @contextlib.contextmanager
    def fake_get_db():
        yield session

    # Fresh snapshot, value far above the sanity ceiling (not a breach — above
    # the floor too) → apply_safety_guards rejects, balance stays NULL.
    row = _null_balance_row(
        snap_observed_at=_dt.datetime.now(_dt.timezone.utc),
        snap_cash_value=65000,
    )
    monkeypatch.setattr(upfb, "get_db", fake_get_db)
    monkeypatch.setattr(upfb, "fetch_accounts", lambda s: [row])
    monkeypatch.setattr(
        upfb, "update_balance_in_db",
        lambda s, account_id, new_balance: updates.append((account_id, new_balance)),
    )
    monkeypatch.setattr(upfb, "send_telegram", lambda msg, no_tg: telegrams.append(msg))
    monkeypatch.setattr(sys, "argv", ["update_prop_farm_balances.py"])

    rc = upfb.main()

    assert rc == 0
    assert updates == []
    session.commit.assert_not_called()
    assert any("UNMEASURABLE" in m and "snapshot rejected" in m for m in telegrams)


def test_main_null_cash_snapshot_defers_apex_intraday_breach(upfb, monkeypatch):
    """Missing cash is not converted to Decimal(0) and must never blow a seat."""
    import contextlib

    session = MagicMock()
    updates: list = []
    telegrams: list[str] = []
    @contextlib.contextmanager
    def fake_get_db():
        yield session

    row = _null_balance_row(
        current_balance=Decimal("49532.30"), high_water_mark=Decimal("51985.84"),
        apex_trail_type="intraday", snap_observed_at=dt.datetime.now(dt.timezone.utc),
        snap_cash_value=None, snap_net_liquidation=Decimal("47000"),
        historical_net_liquidation_peak=Decimal("51985.84"),
    )
    monkeypatch.setattr(upfb, "get_db", fake_get_db)
    monkeypatch.setattr(upfb, "fetch_accounts", lambda _session: [row])
    monkeypatch.setattr(upfb, "update_balance_in_db", lambda *args: updates.append(args))
    monkeypatch.setattr(upfb, "handle_breach", lambda *args, **kwargs: pytest.fail("must not evaluate breach without cash"))
    monkeypatch.setattr(upfb, "send_telegram", lambda message, _no: telegrams.append(message))
    monkeypatch.setattr(sys, "argv", ["update_prop_farm_balances.py"])

    assert upfb.main() == 0
    assert updates == []
    session.commit.assert_not_called()
    assert any("cash_value is NULL" in message for message in telegrams)


def test_main_loaded_balance_stale_snapshot_still_skips(upfb, monkeypatch):
    """A row with a LOADED balance and a stale/missing snapshot keeps the
    pre-#576 skip behavior — the alarm path is NULL-balance-only."""
    import contextlib

    session = MagicMock()
    telegrams: list[str] = []
    updates: list = []

    @contextlib.contextmanager
    def fake_get_db():
        yield session

    row = _null_balance_row(current_balance=Decimal("49500"))
    monkeypatch.setattr(upfb, "get_db", fake_get_db)
    monkeypatch.setattr(upfb, "fetch_accounts", lambda s: [row])
    monkeypatch.setattr(
        upfb, "update_balance_in_db",
        lambda s, account_id, new_balance: updates.append((account_id, new_balance)),
    )
    monkeypatch.setattr(upfb, "send_telegram", lambda msg, no_tg: telegrams.append(msg))
    monkeypatch.setattr(sys, "argv", ["update_prop_farm_balances.py"])

    rc = upfb.main()

    assert rc == 0
    assert updates == []
    session.commit.assert_not_called()
    assert any("skipping" in m for m in telegrams)
    assert not any("UNMEASURABLE" in m for m in telegrams)
