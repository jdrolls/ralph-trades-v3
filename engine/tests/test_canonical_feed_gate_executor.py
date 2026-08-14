"""Executor-level orchestration tests for the #1591 canonical feed gate.

The pure evaluator is covered by test_canonical_feed_gate.py; this file covers
the orchestration seams the review repairs added in executor.py:

  * the dispatch-time _send_order_now() gate (deferred next_bar_open bypass);
  * the healthy-cache monotonic TTL + exact fleet binding (fail closed);
  * refresh failure clearing the healthy binding and transitioning once;
  * thin-contract evidence construction (certified seat, no heartbeat rows);
  * distinct blocked/recovered notification subjects and severities;
  * durable evidence timestamp accuracy (actual/NULL, never NOW()-on-empty).

Requires the real executor import (ib_async) — runs on the VPS venv.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import time
import types
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import pytest

pytest.importorskip("ib_async")
pd = pytest.importorskip("pandas")

from src.live import executor as ex_mod  # noqa: E402
from src.live.executor import StrategyExecutor  # noqa: E402
from src.live.canonical_feed_gate import CanonicalFeedGateDecision  # noqa: E402


def _bars_df(last_bar_utc):
    """Real md_feed.get_bars() shape: DataFrame indexed by UTC-naive DatetimeIndex."""
    idx = pd.DatetimeIndex([pd.Timestamp(last_bar_utc).tz_localize(None)])
    return pd.DataFrame(
        {"Open": [1.0], "High": [1.0], "Low": [1.0], "Close": [1.0], "Volume": [1]},
        index=idx,
    )


def _strategy(strategy_id, instrument, contract, account="Acct-1", enabled=True):
    return SimpleNamespace(
        id=strategy_id,
        instrument_id=instrument,
        live_instrument_id=None,
        is_enabled=enabled,
        broker_account_name=account,
        sim_master_account_name=None,
        sim_account_id=None,
        _nt_contract=contract,
    )


def _fleet_of(strategies):
    return frozenset((s.id, s._nt_contract) for s in strategies if s.is_enabled)


def _make_executor(strategies, md_bars):
    ex = object.__new__(StrategyExecutor)
    ex.strategies = strategies
    ex._canonical_feed_gate_decision = CanonicalFeedGateDecision(
        allowed=False, maintenance_mode=True, healthy_streak=0,
        reasons=("canonical_health_not_refreshed",),
    )
    ex._canonical_feed_healthy_evaluated_mono = None
    ex._canonical_feed_healthy_fleet = None
    ex._canonical_feed_healthy_cache_ttl = 45.0  # startup-cached TTL
    ex._nt_contract_key_for_strategy = lambda s: s._nt_contract
    ex._in_cme_maintenance_halt = lambda: False
    ex._execute_crosstrade = mock.AsyncMock()
    ex._execute_tradovate = mock.AsyncMock()
    ex.broker = "crosstrade"
    md = mock.MagicMock()
    md.get_bars.side_effect = lambda inst, limit=1, include_in_progress=False: (
        _bars_df(md_bars[inst]) if md_bars.get(inst) is not None else pd.DataFrame()
    )
    ex.md_feed = md
    return ex


def _set_healthy(ex, strategies):
    ex._canonical_feed_gate_decision = CanonicalFeedGateDecision(
        allowed=True, maintenance_mode=False, healthy_streak=3, reasons=(),
    )
    ex._canonical_feed_healthy_evaluated_mono = time.monotonic()
    ex._canonical_feed_healthy_fleet = _fleet_of(strategies)


def _set_blocked(ex):
    ex._canonical_feed_gate_decision = CanonicalFeedGateDecision(
        allowed=False, maintenance_mode=True, healthy_streak=0,
        reasons=("nt_provider_not_canonical_ibkr",), transition="blocked",
    )
    ex._canonical_feed_healthy_evaluated_mono = None
    ex._canonical_feed_healthy_fleet = None


def _hb_rows(contract, now, *, lag_s=1.0, samples=6, provider="IBKR"):
    """Heartbeat rows classifying intermittent (lag 1s) or delayed (lag 601s)."""
    rows = []
    for i in range(samples):
        received = now - timedelta(seconds=40 - i * 8)
        rows.append(SimpleNamespace(
            instrument=contract,
            last_tick_utc=received - timedelta(seconds=lag_s),
            received_at=received,
            provider=provider,
            tick_count=5,
        ))
    return rows


def _cert_row(strategy_id, contract, certified_at, status="pass"):
    return SimpleNamespace(
        live_strategy_id=strategy_id, contract_symbol=contract,
        status=status, certified_at=certified_at,
    )


class _Result:
    def __init__(self, rows=(), mapping_row=None):
        self._rows = list(rows)
        self._mapping_row = mapping_row

    def fetchall(self):
        return self._rows

    def mappings(self):
        return self

    def first(self):
        return self._mapping_row


class _FakeDB:
    """Routes the refresh's four SQL statements by content; captures params."""

    def __init__(self, *, state_row=None, heartbeat_rows=(), cert_rows=()):
        self.state_row = state_row
        self.heartbeat_rows = list(heartbeat_rows)
        self.cert_rows = list(cert_rows)
        self.insert_params = None

    def execute(self, clause, params=None):
        sql = str(clause)
        if "INSERT INTO canonical_feed_health_state" in sql:
            self.insert_params = params
            return _Result()
        if "FROM canonical_feed_health_state" in sql:
            return _Result(mapping_row=self.state_row)
        if "FROM nt_tick_heartbeats" in sql:
            return _Result(rows=self.heartbeat_rows)
        if "FROM canonical_contract_certifications" in sql:
            return _Result(rows=self.cert_rows)
        raise AssertionError(f"unexpected SQL: {sql}")

    def commit(self):
        pass


def _fake_get_db(fake):
    @contextlib.contextmanager
    def _cm():
        yield fake
    return _cm


def _settings(**overrides):
    base = dict(
        ralph_canonical_feed_ibkr_reference_max_age_seconds=60.0,
        ralph_canonical_feed_nt_heartbeat_max_age_seconds=60.0,
        ralph_canonical_feed_nt_tick_max_age_seconds=60.0,
        ralph_canonical_feed_certification_max_age_seconds=300.0,
        ralph_canonical_feed_rearm_healthy_cycles=3,
        ralph_canonical_feed_healthy_cache_ttl_seconds=45.0,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _run_refresh(ex, fake_db, settings=None):
    notify = mock.AsyncMock()
    ex._notify_canonical_feed_transition = notify
    with mock.patch.object(ex_mod, "get_db", _fake_get_db(fake_db)), \
         mock.patch("src.config.get_settings", return_value=settings or _settings()):
        asyncio.run(ex._refresh_canonical_feed_health())
    return notify


# ---------------------------------------------------------------------------
# Repair #1: dispatch-time _send_order_now() gate
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("mode", ["signal_close", "next_bar_open"])
def test_dispatch_gate_drops_entries_after_health_transition(mode):
    """Both sync and deferred dispatch re-check the verdict at the chokepoint."""
    ex = _make_executor([], {})
    _set_blocked(ex)
    strategy = _strategy(7, "GC.v.0", "GC 08-26")
    # No "action" key: if the gate fails to return, signal["action"] raises.
    asyncio.run(ex._send_order_now(strategy, {}, mode=mode))
    ex._execute_crosstrade.assert_not_awaited()
    ex._execute_tradovate.assert_not_awaited()


def test_dispatch_gate_passes_when_healthy():
    """Control: a healthy, fleet-bound verdict reaches broker/order work."""
    strategy = _strategy(7, "GC.v.0", "GC 08-26")
    ex = _make_executor([strategy], {})
    _set_healthy(ex, [strategy])
    with pytest.raises(KeyError):  # signal["action"] — past the gate
        asyncio.run(ex._send_order_now(strategy, {}, mode="signal_close"))


def test_dispatch_gate_rejects_strategy_not_in_bound_fleet():
    """A removed strategy's queued entry cannot reuse the remaining fleet verdict."""
    active = _strategy(7, "GC.v.0", "GC 08-26")
    removed = _strategy(8, "PL.v.0", "PL 10-26")
    ex = _make_executor([active], {})
    _set_healthy(ex, [active])
    asyncio.run(ex._send_order_now(
        removed,
        {"action": "Buy", "reason": "stale_pending_entry"},
        mode="next_bar_open",
    ))
    ex._execute_crosstrade.assert_not_awaited()
    ex._execute_tradovate.assert_not_awaited()


def test_deferred_entry_queued_while_healthy_dropped_after_transition():
    """End-to-end: queue under healthy, watchdog transitions, dispatch drops."""
    now = datetime.now(timezone.utc)
    gc = _strategy(7, "GC.v.0", "GC 08-26")
    ex = _make_executor([gc], {"GC.v.0": now - timedelta(seconds=2)})
    certs = [_cert_row(7, "GC 08-26", now - timedelta(seconds=5))]
    healthy_db = _FakeDB(
        state_row={"maintenance_mode": False, "healthy_streak": 3},
        heartbeat_rows=_hb_rows("GC 08-26", now),
        cert_rows=certs,
    )
    _run_refresh(ex, healthy_db)
    assert ex._canonical_feed_gate_decision.allowed

    # execute_signal queues a next_bar_open entry while healthy.
    ex._pending_next_bar_entries = {7: {
        "strategy": gc,
        "signal": {"action": "Buy", "reason": "test_signal"},
        "bar_close_ts": (now - timedelta(minutes=2)).isoformat(),
        "timeout_at_monotonic": time.monotonic() + 300.0,
        "timeout_seconds": 300.0,
    }}

    # Health transitions to blocked BEFORE the deferred dispatch fires.
    broken_db = _FakeDB(
        state_row={"maintenance_mode": False, "healthy_streak": 3},
        heartbeat_rows=_hb_rows("GC 08-26", now, provider="Rithmic"),
        cert_rows=certs,
    )
    notify = _run_refresh(ex, broken_db)
    assert not ex._canonical_feed_gate_decision.allowed
    assert ex._canonical_feed_gate_decision.transition == "blocked"
    assert notify.await_count == 1

    asyncio.run(ex._process_pending_next_bar_entries())
    assert 7 not in ex._pending_next_bar_entries  # popped and dropped
    ex._execute_crosstrade.assert_not_awaited()
    ex._execute_tradovate.assert_not_awaited()


# ---------------------------------------------------------------------------
# Repair #2: healthy cache TTL + exact fleet binding
# ---------------------------------------------------------------------------

def test_healthy_cache_expires_by_monotonic_ttl():
    now = datetime.now(timezone.utc)
    gc = _strategy(7, "GC.v.0", "GC 08-26")
    ex = _make_executor([gc], {"GC.v.0": now - timedelta(seconds=2)})
    _run_refresh(ex, _FakeDB(
        state_row={"maintenance_mode": False, "healthy_streak": 3},
        heartbeat_rows=_hb_rows("GC 08-26", now),
        cert_rows=[_cert_row(7, "GC 08-26", now - timedelta(seconds=5))],
    ))
    assert ex._canonical_feed_entry_allowed(gc)
    # Age the verdict past the 45s TTL on the monotonic clock.
    ex._canonical_feed_healthy_evaluated_mono -= 46.0
    assert not ex._canonical_feed_entry_allowed(gc)


def test_exact_fleet_change_invalidates_all_normal_entries():
    now = datetime.now(timezone.utc)
    gc = _strategy(7, "GC.v.0", "GC 08-26")
    pl = _strategy(8, "PL.v.0", "PL 10-26")
    ex = _make_executor([gc, pl], {
        "GC.v.0": now - timedelta(seconds=2),
        "PL.v.0": now - timedelta(seconds=2),
    })
    _run_refresh(ex, _FakeDB(
        state_row={"maintenance_mode": False, "healthy_streak": 3},
        heartbeat_rows=_hb_rows("GC 08-26", now),
        cert_rows=[
            _cert_row(7, "GC 08-26", now - timedelta(seconds=5)),
            _cert_row(8, "PL 10-26", now - timedelta(seconds=5)),
        ],
    ))
    assert ex._canonical_feed_entry_allowed(gc)

    # A hot-loaded seat blocks the WHOLE fleet, not just itself.
    ex.strategies = [gc, pl, _strategy(9, "ES.v.0", "ES 09-26")]
    assert not ex._canonical_feed_entry_allowed(gc)
    assert not ex._canonical_feed_entry_allowed(pl)

    # A changed seat (roll-day contract move) also blocks the whole fleet.
    ex.strategies = [gc, _strategy(8, "PL.v.0", "PL 01-27")]
    assert not ex._canonical_feed_entry_allowed(gc)

    # A removed seat changes the exact set too.
    ex.strategies = [gc]
    assert not ex._canonical_feed_entry_allowed(gc)


@pytest.mark.parametrize(
    "mono,fleet",
    [
        ("not-a-float", frozenset({(7, "GC 08-26")})),   # malformed timestamp
        (True, frozenset({(7, "GC 08-26")})),            # bool is not a clock
        (None, frozenset({(7, "GC 08-26")})),            # missing timestamp
        ("fresh", "not-a-frozenset"),                    # malformed fleet binding
        ("fresh", None),                                 # missing fleet binding
        ("fresh", {(7, "GC 08-26")}),                    # plain set, not frozenset
        ("future", frozenset({(7, "GC 08-26")})),        # clock-insane timestamp
    ],
)
def test_malformed_cache_metadata_blocks(mono, fleet):
    gc = _strategy(7, "GC.v.0", "GC 08-26")
    ex = _make_executor([gc], {})
    _set_healthy(ex, [gc])
    if mono == "fresh":
        mono = time.monotonic()
    elif mono == "future":
        mono = time.monotonic() + 100.0
    ex._canonical_feed_healthy_evaluated_mono = mono
    ex._canonical_feed_healthy_fleet = fleet
    assert not ex._canonical_feed_entry_allowed(gc)


def test_fleet_derivation_raise_blocks():
    gc = _strategy(7, "GC.v.0", "GC 08-26")
    ex = _make_executor([gc], {})
    _set_healthy(ex, [gc])

    def _boom(strategy):
        raise RuntimeError("contract resolution exploded")

    ex._nt_contract_key_for_strategy = _boom
    assert not ex._canonical_feed_entry_allowed(gc)


def test_simralph_canary_exception_remains_exact_and_narrow():
    ex = _make_executor([], {})
    _set_blocked(ex)
    canary = _strategy(1, "GC.v.0", "GC 08-26", account="SimRalph-Test")
    near_miss = _strategy(2, "GC.v.0", "GC 08-26", account="simralph-test")
    normal = _strategy(3, "GC.v.0", "GC 08-26", account="Acct-1")
    assert ex._canonical_feed_entry_allowed(canary)
    assert not ex._canonical_feed_entry_allowed(near_miss)
    assert not ex._canonical_feed_entry_allowed(normal)


# ---------------------------------------------------------------------------
# Repair #2 (cont.): refresh failure clears the binding and transitions once
# ---------------------------------------------------------------------------

def test_refresh_failure_clears_healthy_binding_and_transitions_once():
    gc = _strategy(7, "GC.v.0", "GC 08-26")
    ex = _make_executor([gc], {"GC.v.0": datetime.now(timezone.utc)})
    _set_healthy(ex, [gc])
    notify = mock.AsyncMock()
    ex._notify_canonical_feed_transition = notify

    def _boom():
        raise RuntimeError("db down")

    with mock.patch.object(ex_mod, "get_db", _boom), \
         mock.patch("src.config.get_settings", return_value=_settings()):
        asyncio.run(ex._refresh_canonical_feed_health())

    first = ex._canonical_feed_gate_decision
    assert not first.allowed and first.maintenance_mode
    assert first.transition == "blocked"
    assert ex._canonical_feed_healthy_evaluated_mono is None
    assert ex._canonical_feed_healthy_fleet is None
    assert notify.await_count == 1

    # A second consecutive failure is the SAME transition: no repeat alert.
    with mock.patch.object(ex_mod, "get_db", _boom), \
         mock.patch("src.config.get_settings", return_value=_settings()):
        asyncio.run(ex._refresh_canonical_feed_health())
    assert ex._canonical_feed_gate_decision.transition is None
    assert notify.await_count == 1


# ---------------------------------------------------------------------------
# Repair #3: thin-contract executor evidence construction
# ---------------------------------------------------------------------------

def test_thin_certified_contract_without_heartbeat_rows_evaluates_allowed():
    """GC healthy heartbeat + PL certified with NO PL heartbeat: no raise, allowed."""
    now = datetime.now(timezone.utc)
    gc = _strategy(7, "GC.v.0", "GC 08-26")
    pl = _strategy(8, "PL.v.0", "PL 10-26")
    ex = _make_executor([gc, pl], {
        "GC.v.0": now - timedelta(seconds=2),
        "PL.v.0": now - timedelta(seconds=2),
    })
    fake = _FakeDB(
        state_row={"maintenance_mode": False, "healthy_streak": 3},
        heartbeat_rows=_hb_rows("GC 08-26", now),  # no PL rows at all
        cert_rows=[
            _cert_row(7, "GC 08-26", now - timedelta(seconds=5)),
            _cert_row(8, "PL 10-26", now - timedelta(seconds=5)),
        ],
    )
    _run_refresh(ex, fake)
    decision = ex._canonical_feed_gate_decision
    assert decision.allowed, decision.reasons
    # The healthy verdict is bound for the entry read path.
    assert ex._canonical_feed_healthy_evaluated_mono is not None
    assert ex._canonical_feed_healthy_fleet == frozenset({(7, "GC 08-26"), (8, "PL 10-26")})
    assert ex._canonical_feed_entry_allowed(pl)

    # Durable evidence: PL's absence is auditable, not an exception.
    evidence = json.loads(fake.insert_params["predicate_evidence"])
    assert evidence["contracts_without_heartbeat_rows"] == ["PL 10-26"]
    assert evidence["heartbeat_contracts"]["GC 08-26"]["classification"] == "intermittent"
    assert evidence["heartbeat_contracts"]["GC 08-26"]["provider"] == "IBKR"
    assert evidence["certifications"]["8:PL 10-26"]["status"] == "pass"
    assert evidence["certifications"]["8:PL 10-26"]["certified_at"] is not None


def test_thin_contracts_old_last_tick_does_not_stale_out_fleet():
    """The freshest available heartbeat/Last tick — not the minimum across
    contracts — feeds the freshness predicates.  PL rows arrive FRESH (provider
    IBKR) but its Last tick is legitimately 10 minutes old and non-advancing
    (thin contract): the fleet still evaluates healthy because GC's window
    proves feed health and PL's #1592 certification carries the seat."""
    now = datetime.now(timezone.utc)
    gc = _strategy(7, "GC.v.0", "GC 08-26")
    pl = _strategy(8, "PL.v.0", "PL 10-26")
    ex = _make_executor([gc, pl], {
        "GC.v.0": now - timedelta(seconds=2),
        "PL.v.0": now - timedelta(seconds=2),
    })
    stale_tick = now - timedelta(minutes=10)
    pl_rows = [
        SimpleNamespace(
            instrument="PL 10-26", last_tick_utc=stale_tick,
            received_at=now - timedelta(seconds=40 - i * 8),
            provider="IBKR", tick_count=0,
        )
        for i in range(6)
    ]
    fake = _FakeDB(
        state_row={"maintenance_mode": False, "healthy_streak": 3},
        heartbeat_rows=_hb_rows("GC 08-26", now) + pl_rows,
        cert_rows=[
            _cert_row(7, "GC 08-26", now - timedelta(seconds=5)),
            _cert_row(8, "PL 10-26", now - timedelta(seconds=5)),
        ],
    )
    _run_refresh(ex, fake)
    assert ex._canonical_feed_gate_decision.allowed, ex._canonical_feed_gate_decision.reasons
    # Persisted Last tick is GC's fresh tick, not PL's 10-minute-old one.
    assert fake.insert_params["nt_last_tick_at"] > now - timedelta(seconds=60)


def test_recent_delayed_regime_is_not_masked_by_healthy_history():
    """A sibling's healthy window cannot hide a contract that just switched to
    NT's fixed-offset delayed mode while older healthy rows remain in the 5-minute
    query history."""
    now = datetime.now(timezone.utc)
    gc = _strategy(7, "GC.v.0", "GC 08-26")
    pl = _strategy(8, "PL.v.0", "PL 10-26")
    ex = _make_executor([gc, pl], {
        "GC.v.0": now - timedelta(seconds=2),
        "PL.v.0": now - timedelta(seconds=2),
    })
    healthy_history = [
        SimpleNamespace(
            instrument="PL 10-26",
            last_tick_utc=received - timedelta(seconds=1),
            received_at=received,
            provider="IBKR",
            tick_count=5,
        )
        for received in (
            now - timedelta(seconds=280),
            now - timedelta(seconds=240),
            now - timedelta(seconds=200),
            now - timedelta(seconds=160),
        )
    ]
    delayed_tail = [
        SimpleNamespace(
            instrument="PL 10-26",
            last_tick_utc=received - timedelta(seconds=601),
            received_at=received,
            provider="IBKR",
            tick_count=5,
        )
        for received in (
            now - timedelta(seconds=45),
            now - timedelta(seconds=30),
            now - timedelta(seconds=15),
            now,
        )
    ]
    fake = _FakeDB(
        state_row={"maintenance_mode": False, "healthy_streak": 3},
        heartbeat_rows=_hb_rows("GC 08-26", now) + healthy_history + delayed_tail,
        cert_rows=[
            _cert_row(7, "GC 08-26", now - timedelta(seconds=5)),
            _cert_row(8, "PL 10-26", now - timedelta(seconds=5)),
        ],
    )
    notify = _run_refresh(ex, fake)
    decision = ex._canonical_feed_gate_decision
    assert not decision.allowed
    assert "nt_heartbeat_delayed" in decision.reasons
    assert decision.transition == "blocked"
    assert not ex._canonical_feed_entry_allowed(gc)
    assert not ex._canonical_feed_entry_allowed(pl)
    assert fake.insert_params["fixed_delay_observed_at"] is not None
    evidence = json.loads(fake.insert_params["predicate_evidence"])
    assert evidence["heartbeat_contracts"]["PL 10-26"]["classification"] == "delayed"
    assert evidence["heartbeat_contracts"]["PL 10-26"]["window"]["samples"] == 4
    assert notify.await_count == 1


def test_monotonic_exporter_transition_blocks_stale_tick_activity():
    """When NT switches to delayed data without restarting, the exporter keeps
    its Last clock monotonic: stale events increment tick_count while the clock
    stays pinned. That mixed/frozen shape must still block the fleet."""
    now = datetime.now(timezone.utc)
    gc = _strategy(7, "GC.v.0", "GC 08-26")
    pl = _strategy(8, "PL.v.0", "PL 10-26")
    ex = _make_executor([gc, pl], {
        "GC.v.0": now - timedelta(seconds=2),
        "PL.v.0": now - timedelta(seconds=2),
    })
    pinned_tick = now - timedelta(seconds=91)
    transition_rows = [
        SimpleNamespace(
            instrument="PL 10-26",
            last_tick_utc=pinned_tick,
            received_at=received,
            provider="IBKR",
            tick_count=5,
        )
        for received in (
            now - timedelta(seconds=45),
            now - timedelta(seconds=30),
            now - timedelta(seconds=15),
            now,
        )
    ]
    fake = _FakeDB(
        state_row={"maintenance_mode": False, "healthy_streak": 3},
        heartbeat_rows=_hb_rows("GC 08-26", now) + transition_rows,
        cert_rows=[
            _cert_row(7, "GC 08-26", now - timedelta(seconds=5)),
            _cert_row(8, "PL 10-26", now - timedelta(seconds=5)),
        ],
    )
    _run_refresh(ex, fake)
    decision = ex._canonical_feed_gate_decision
    assert not decision.allowed
    assert "nt_heartbeat_stale_activity" in decision.reasons
    evidence = json.loads(fake.insert_params["predicate_evidence"])
    assert evidence["heartbeat_contracts"]["PL 10-26"]["classification"] == "frozen"
    assert evidence["heartbeat_contracts"]["PL 10-26"]["window"]["tick_count"] == 20


def test_no_heartbeat_rows_at_all_still_blocks():
    """Thin-contract tolerance is not a blanket pass: the evaluator still
    requires at least one valid explicit-IBKR window."""
    now = datetime.now(timezone.utc)
    gc = _strategy(7, "GC.v.0", "GC 08-26")
    ex = _make_executor([gc], {"GC.v.0": now - timedelta(seconds=2)})
    fake = _FakeDB(
        state_row={"maintenance_mode": False, "healthy_streak": 3},
        heartbeat_rows=[],
        cert_rows=[_cert_row(7, "GC 08-26", now - timedelta(seconds=5))],
    )
    _run_refresh(ex, fake)
    decision = ex._canonical_feed_gate_decision
    assert not decision.allowed
    assert "nt_heartbeat_classification_unproven" in decision.reasons


def test_malformed_heartbeat_rows_are_skipped_not_fatal():
    now = datetime.now(timezone.utc)
    gc = _strategy(7, "GC.v.0", "GC 08-26")
    ex = _make_executor([gc], {"GC.v.0": now - timedelta(seconds=2)})
    rows = _hb_rows("GC 08-26", now) + [
        SimpleNamespace(instrument="GC 08-26", last_tick_utc=None,
                        received_at=now, provider="IBKR", tick_count=1),
        SimpleNamespace(instrument="GC 08-26", last_tick_utc=now,
                        received_at=None, provider="IBKR", tick_count=1),
    ]
    fake = _FakeDB(
        state_row={"maintenance_mode": False, "healthy_streak": 3},
        heartbeat_rows=rows,
        cert_rows=[_cert_row(7, "GC 08-26", now - timedelta(seconds=5))],
    )
    _run_refresh(ex, fake)
    assert ex._canonical_feed_gate_decision.allowed


# ---------------------------------------------------------------------------
# Repair #4: distinct transition subjects/severities
# ---------------------------------------------------------------------------

def _capture_notify_module():
    calls = []
    fake_module = types.ModuleType("notify")

    def _notify(alert_type, subject, severity, message, **kwargs):
        calls.append({
            "alert_type": alert_type, "subject": subject,
            "severity": severity, "message": message, "kwargs": kwargs,
        })

    fake_module.notify = _notify
    return fake_module, calls


@pytest.mark.parametrize("order", [("blocked", "recovered"), ("recovered", "blocked")])
def test_transition_subjects_and_severities_are_distinct(order):
    """A recovery WARNING can never dedup-suppress a CRITICAL block (and the
    reverse): each transition dedups under its own stable subject."""
    ex = _make_executor([], {})
    decisions = {
        "blocked": CanonicalFeedGateDecision(
            allowed=False, maintenance_mode=True, healthy_streak=0,
            reasons=("nt_tick_unproven",), transition="blocked",
        ),
        "recovered": CanonicalFeedGateDecision(
            allowed=True, maintenance_mode=False, healthy_streak=3,
            reasons=(), transition="recovered",
        ),
    }
    fake_module, calls = _capture_notify_module()
    with mock.patch.dict(sys.modules, {"notify": fake_module}):
        for name in order:
            asyncio.run(ex._notify_canonical_feed_transition(decisions[name]))
    assert [c["subject"] for c in calls] == [f"ralph_new_entries:{name}" for name in order]
    expected_severity = {"blocked": "CRITICAL", "recovered": "WARNING"}
    for call, name in zip(calls, order):
        assert call["alert_type"] == "canonical_feed_health"
        assert call["severity"] == expected_severity[name]
        assert call["kwargs"]["source"] == "engine/src/live/executor.py"
        assert call["kwargs"]["dedup_minutes"] == 60
        assert call["kwargs"]["payload"]["transition"] == name


def test_notification_failure_does_not_rewrite_persisted_recovery():
    """A notification-only fault must not contradict the committed health row."""
    now = datetime.now(timezone.utc)
    gc = _strategy(7, "GC.v.0", "GC 08-26")
    ex = _make_executor([gc], {"GC.v.0": now - timedelta(seconds=2)})
    fake = _FakeDB(
        state_row={"maintenance_mode": True, "healthy_streak": 2},
        heartbeat_rows=_hb_rows("GC 08-26", now),
        cert_rows=[_cert_row(7, "GC 08-26", now - timedelta(seconds=5))],
    )
    ex._notify_canonical_feed_transition = mock.AsyncMock(
        side_effect=RuntimeError("notification transport unavailable")
    )
    with mock.patch.object(ex_mod, "get_db", _fake_get_db(fake)), \
         mock.patch("src.config.get_settings", return_value=_settings()):
        asyncio.run(ex._refresh_canonical_feed_health())

    decision = ex._canonical_feed_gate_decision
    assert decision.allowed
    assert decision.transition == "recovered"
    assert fake.insert_params["maintenance_mode"] is False
    assert ex._canonical_feed_healthy_evaluated_mono is not None
    assert ex._canonical_feed_healthy_fleet == frozenset({(7, "GC 08-26")})
    assert ex._notify_canonical_feed_transition.await_count == 1


# ---------------------------------------------------------------------------
# Repair #5: durable evidence timestamp accuracy
# ---------------------------------------------------------------------------

def test_certification_observed_at_uses_latest_actual_timestamp():
    now = datetime.now(timezone.utc)
    gc = _strategy(7, "GC.v.0", "GC 08-26")
    pl = _strategy(8, "PL.v.0", "PL 10-26")
    ex = _make_executor([gc, pl], {
        "GC.v.0": now - timedelta(seconds=2),
        "PL.v.0": now - timedelta(seconds=2),
    })
    older = now - timedelta(seconds=200)
    newer = now - timedelta(seconds=30)
    fake = _FakeDB(
        state_row={"maintenance_mode": False, "healthy_streak": 3},
        heartbeat_rows=_hb_rows("GC 08-26", now),
        cert_rows=[_cert_row(7, "GC 08-26", older), _cert_row(8, "PL 10-26", newer)],
    )
    _run_refresh(ex, fake)
    params = fake.insert_params
    assert params["certification_observed_at"] == newer
    assert params["fixed_delay_observed_at"] is None  # no delayed evidence


def test_no_certificate_observed_persists_null_not_now():
    """#1592 has not deployed in this scenario: the empty table must persist
    certification_observed_at=NULL, never NOW()-on-empty."""
    now = datetime.now(timezone.utc)
    gc = _strategy(7, "GC.v.0", "GC 08-26")
    ex = _make_executor([gc], {"GC.v.0": now - timedelta(seconds=2)})
    fake = _FakeDB(
        state_row={"maintenance_mode": True, "healthy_streak": 0},
        heartbeat_rows=_hb_rows("GC 08-26", now),
        cert_rows=[],
    )
    _run_refresh(ex, fake)
    params = fake.insert_params
    assert params["certification_observed_at"] is None
    assert "exact_contract_certification_unproven" in json.loads(params["reasons"])
    assert not ex._canonical_feed_gate_decision.allowed


def test_fixed_delay_observed_at_set_only_when_delayed_evidence_seen():
    now = datetime.now(timezone.utc)
    gc = _strategy(7, "GC.v.0", "GC 08-26")
    ex = _make_executor([gc], {"GC.v.0": now - timedelta(seconds=2)})
    fake = _FakeDB(
        state_row={"maintenance_mode": False, "healthy_streak": 3},
        heartbeat_rows=_hb_rows("GC 08-26", now, lag_s=601.0),  # delayed signature
        cert_rows=[_cert_row(7, "GC 08-26", now - timedelta(seconds=5))],
    )
    _run_refresh(ex, fake)
    params = fake.insert_params
    assert "nt_heartbeat_delayed" in json.loads(params["reasons"])
    assert params["fixed_delay_observed_at"] is not None
    assert not ex._canonical_feed_gate_decision.allowed
