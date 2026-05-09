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


# ---------------------------------------------------------------------------
# Module stubbing — `update_prop_farm_balances.py` imports get_db at module
# top; that pulls in the full SQLAlchemy stack. Stub it before import so the
# test runs without a database. Mirrors the pattern in test_live_risk.py.
# ---------------------------------------------------------------------------

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_SCRIPTS_DIR = os.path.join(_REPO_ROOT, "scripts")


def _install_stub_modules() -> None:
    # Drop any sibling MagicMock pollution of src.config — see candidate
    # gotcha "Sibling pytest sys.modules pollution". We need the real
    # firm_configs to be importable when the script lazily imports it.
    for mod in [
        "src.database",
        "src.database.connection",
        "requests",
        "sqlalchemy",
    ]:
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


@pytest.fixture(scope="module")
def upfb():
    """Import scripts/update_prop_farm_balances under stubs and return the module."""
    _install_stub_modules()
    sys.path.insert(0, _SCRIPTS_DIR)
    if "update_prop_farm_balances" in sys.modules:
        importlib.reload(sys.modules["update_prop_farm_balances"])
    mod = importlib.import_module("update_prop_farm_balances")
    return mod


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
# detect_breach — exercises real firm_configs values
# ---------------------------------------------------------------------------

def test_detect_breach_apex_50k_above_all_floors(upfb):
    # Apex 50K: trailing_drawdown=2000 → trailing floor=48000;
    # daily_loss_limit=1000 → DLL floor=49000. 49500 is above both.
    breached, reason = upfb.detect_breach("apex", 50000, Decimal("49500"))
    assert breached is False
    assert reason is None


def test_detect_breach_apex_50k_below_trailing_floor(upfb):
    # 47000 < trailing floor 48000 (and also < DLL floor 49000) — breach.
    breached, reason = upfb.detect_breach("apex", 50000, Decimal("47000"))
    assert breached is True
    # Either floor message acceptable; both floors are crossed.
    assert "floor" in reason


def test_detect_breach_apex_50k_below_dll_floor_only(upfb):
    # 48500 sits between trailing floor (48000) and DLL floor (49000) —
    # breach via DLL only. Confirms the DLL branch is reachable when the
    # trailing-floor check would have passed.
    breached, reason = upfb.detect_breach("apex", 50000, Decimal("48500"))
    assert breached is True
    assert "DLL floor" in reason


def test_detect_breach_blusky_50k_below_dll_floor(upfb):
    # BluSky 50K daily_loss_limit=1000, trailing_drawdown=2000.
    # Balance 49100 is above trailing floor (48000) but below DLL floor (49000).
    breached, reason = upfb.detect_breach("blusky", 50000, Decimal("48900"))
    assert breached is True
    # Either floor can fire first; reason text mentions a floor.
    assert "floor" in reason


def test_detect_breach_unknown_firm_no_breach(upfb):
    """Unknown firm → return (False, None) instead of raising — safer fallback."""
    breached, reason = upfb.detect_breach("does_not_exist", 50000, Decimal("1.00"))
    assert breached is False
    assert reason is None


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
    # Open position present → refuse, no DB writes for blow/disable.
    sess = _stub_session_for_strategies([1, 0])
    sent: list[str] = []
    monkeypatch.setattr(upfb, "send_telegram", lambda m, no: sent.append(m))
    monkeypatch.setattr(upfb, "mark_account_blown", MagicMock())
    monkeypatch.setattr(upfb, "disable_strategy", MagicMock())
    args = SimpleNamespace(dry_run=False, no_telegram=False)

    row = {
        "id": 99,
        "account_name": "TEST-OPEN",
        "firm": "apex",
        "sim_account_id": 26,
    }
    outcome, disabled = upfb.handle_breach(sess, row, Decimal("47000"), "test-breach", args)
    assert outcome == "refused_open"
    assert disabled == []
    assert upfb.mark_account_blown.call_count == 0
    assert upfb.disable_strategy.call_count == 0
    assert any("AUTO-BLOWN REFUSED" in m for m in sent)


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
