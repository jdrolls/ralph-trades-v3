"""Deterministic fail-closed contract tests for #1591.

#1591 is the canonical-feed CONSUMER/GATE only.  #1592 (blocked until #1590 is
deployed) is the separate authoritative certification producer, so no
certification writer exists here and an empty certifications table MUST keep
normal entries blocked (see test_one_missing_failed_or_stale_contract_...
and the migration header).
"""
from __future__ import annotations

import importlib.util
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

live_dir = Path(__file__).resolve().parents[1] / "src/live"
src_package = types.ModuleType("src")
src_package.__path__ = [str(live_dir.parent)]
live_package = types.ModuleType("src.live")
live_package.__path__ = [str(live_dir)]
sys.modules.setdefault("src", src_package)
sys.modules.setdefault("src.live", live_package)
stale_spec = importlib.util.spec_from_file_location("src.live.stale_tick_detector", live_dir / "stale_tick_detector.py")
stale_module = importlib.util.module_from_spec(stale_spec)
sys.modules[stale_spec.name] = stale_module
stale_spec.loader.exec_module(stale_module)

path = live_dir / "canonical_feed_gate.py"
spec = importlib.util.spec_from_file_location("_canonical_feed_gate", path)
mod = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = mod
spec.loader.exec_module(mod)

Certification = mod.ContractCertification
Evidence = mod.CanonicalFeedEvidence
Config = mod.CanonicalFeedGateConfig
State = mod.CanonicalFeedHealthState
Window = mod.HeartbeatWindow
check = mod.evaluate_canonical_feed_gate

NOW = datetime(2026, 8, 13, 15, tzinfo=timezone.utc)
CONFIG = Config(rearm_healthy_cycles=3)


def healthy_window(**changes):
    values = dict(
        first_received_utc=NOW - timedelta(seconds=40),
        last_received_utc=NOW - timedelta(seconds=1),
        first_last_tick_utc=NOW - timedelta(seconds=40),
        last_last_tick_utc=NOW - timedelta(seconds=1),
        tick_count=60,
        samples=8,
        min_lag_s=0.5,
    )
    values.update(changes)
    return Window(**values)


def healthy(**changes):
    values = dict(
        ralph_ibkr_bar_at=NOW - timedelta(seconds=1),
        nt_heartbeat_at=NOW - timedelta(seconds=1),
        nt_provider="IBKR",
        nt_last_tick_at=NOW - timedelta(seconds=1),
        nt_heartbeat_windows=(("GC 08-26", healthy_window()),),
        enabled_seats=((7, "GC 08-26"),),
        certifications=(Certification(7, "GC 08-26", "pass", NOW - timedelta(seconds=1)),),
    )
    values.update(changes)
    return Evidence(**values)


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"ralph_ibkr_bar_at": NOW - timedelta(seconds=61)}, "ralph_ibkr_reference_unproven"),
        ({"nt_heartbeat_at": NOW - timedelta(seconds=61)}, "nt_heartbeat_unproven"),
        ({"nt_last_tick_at": NOW - timedelta(seconds=61)}, "nt_tick_unproven"),
    ],
)
def test_each_required_freshness_predicate_fails_closed(change, reason):
    decision = check(now_utc=NOW, evidence=healthy(**change), state=State(False, 3), config=CONFIG)
    assert not decision.allowed
    assert decision.maintenance_mode
    assert reason in decision.reasons
    assert decision.transition == "blocked"


@pytest.mark.parametrize("provider", [None, "", "NT", "IBKR (connection)", "ibkr", "Rithmic"])
def test_missing_generic_or_ambiguous_provider_blocks(provider):
    decision = check(now_utc=NOW, evidence=healthy(nt_provider=provider), state=State(False, 3), config=CONFIG)
    assert not decision.allowed
    assert "nt_provider_not_canonical_ibkr" in decision.reasons


@pytest.mark.parametrize(
    "window",
    [
        healthy_window(  # advancing but never current: the delayed-data shape
            first_last_tick_utc=NOW - timedelta(seconds=640),
            last_last_tick_utc=NOW - timedelta(seconds=601),
            min_lag_s=601.0,
        ),
        healthy_window(  # clock did not advance: frozen
            first_last_tick_utc=NOW - timedelta(seconds=600),
            last_last_tick_utc=NOW - timedelta(seconds=600),
            tick_count=0,
            min_lag_s=600.0,
        ),
        healthy_window(samples=1),  # classifier cannot prove a mode
        None,
    ],
)
def test_delayed_frozen_unknown_or_missing_classification_blocks(window):
    windows = (("GC 08-26", window),) if window is not None else ()
    decision = check(now_utc=NOW, evidence=healthy(nt_heartbeat_windows=windows), state=State(False, 3), config=CONFIG)
    assert not decision.allowed
    assert "nt_heartbeat_classification_unproven" in decision.reasons


def test_proven_intermittent_classification_passes_after_rearm():
    decision = check(now_utc=NOW, evidence=healthy(), state=State(True, 2), config=CONFIG)
    assert decision.allowed
    assert decision.transition == "recovered"


def test_thin_contract_needs_certification_not_its_own_heartbeat_window():
    """#1592: one healthy IBKR heartbeat proves fleet state; certs prove seats."""
    seats = ((7, "GC 08-26"), (8, "PL 10-26"))
    certifications = (
        Certification(7, "GC 08-26", "pass", NOW - timedelta(seconds=1)),
        Certification(8, "PL 10-26", "pass", NOW - timedelta(seconds=1)),
    )
    decision = check(
        now_utc=NOW,
        evidence=healthy(
            enabled_seats=seats,
            nt_heartbeat_windows=(("GC 08-26", healthy_window()),),
            certifications=certifications,
        ),
        state=State(False, 3),
        config=CONFIG,
    )
    assert decision.allowed


def test_any_available_delayed_window_blocks_the_fleet():
    delayed = healthy_window(
        first_last_tick_utc=NOW - timedelta(seconds=640),
        last_last_tick_utc=NOW - timedelta(seconds=601),
        min_lag_s=601.0,
    )
    decision = check(
        now_utc=NOW,
        evidence=healthy(nt_heartbeat_windows=(("GC 08-26", healthy_window()), ("PL 10-26", delayed))),
        state=State(False, 3),
        config=CONFIG,
    )
    assert not decision.allowed
    assert "nt_heartbeat_delayed" in decision.reasons


def test_stale_tick_activity_blocks_before_delayed_mode_settles():
    seats = ((7, "GC 08-26"), (8, "PL 10-26"))
    certifications = (
        Certification(7, "GC 08-26", "pass", NOW - timedelta(seconds=1)),
        Certification(8, "PL 10-26", "pass", NOW - timedelta(seconds=1)),
    )
    provider_transition = Window(
        first_received_utc=NOW - timedelta(seconds=90),
        last_received_utc=NOW,
        first_last_tick_utc=NOW - timedelta(seconds=91),
        last_last_tick_utc=NOW - timedelta(seconds=91),
        tick_count=20,
        samples=4,
        min_lag_s=1.0,
    )
    decision = check(
        now_utc=NOW,
        evidence=healthy(
            enabled_seats=seats,
            nt_heartbeat_windows=(
                ("GC 08-26", healthy_window()),
                ("PL 10-26", provider_transition),
            ),
            certifications=certifications,
        ),
        state=State(False, 3),
        config=CONFIG,
    )
    assert not decision.allowed
    assert "nt_heartbeat_stale_activity" in decision.reasons

    # A genuinely thin contract has no recent Last events; its fresh #1592
    # bid/ask certification remains authoritative while GC proves fleet health.
    thin = Window(
        first_received_utc=provider_transition.first_received_utc,
        last_received_utc=provider_transition.last_received_utc,
        first_last_tick_utc=provider_transition.first_last_tick_utc,
        last_last_tick_utc=provider_transition.last_last_tick_utc,
        tick_count=0,
        samples=4,
        min_lag_s=1.0,
    )
    thin_decision = check(
        now_utc=NOW,
        evidence=healthy(
            enabled_seats=seats,
            nt_heartbeat_windows=(("GC 08-26", healthy_window()), ("PL 10-26", thin)),
            certifications=certifications,
        ),
        state=State(False, 3),
        config=CONFIG,
    )
    assert thin_decision.allowed


def test_one_missing_failed_or_stale_contract_certification_blocks_the_fleet():
    seats = ((7, "GC 08-26"), (8, "ES 09-26"))
    cases = [
        (Certification(7, "GC 08-26", "pass", NOW),),
        (Certification(7, "GC 08-26", "pass", NOW), Certification(8, "ES 09-26", "fail", NOW)),
        (Certification(7, "GC 08-26", "pass", NOW), Certification(8, "ES 09-26", "pass", NOW - timedelta(seconds=301))),
    ]
    for certifications in cases:
        decision = check(
            now_utc=NOW,
            evidence=healthy(
                enabled_seats=seats,
                nt_heartbeat_windows=(("GC 08-26", healthy_window()), ("ES 09-26", healthy_window())),
                certifications=certifications,
            ),
            state=State(False, 3),
            config=CONFIG,
        )
        assert not decision.allowed
        assert "exact_contract_certification_unproven" in decision.reasons


def test_malformed_evidence_blocks():
    assert not check(now_utc=NOW, evidence=None, state=State(False, 3), config=CONFIG).allowed
    assert "malformed_gate_evidence" in check(now_utc=NOW, evidence=healthy(), state=State(True, -1), config=CONFIG).reasons


def test_maintenance_requires_n_healthy_cycles_then_emits_one_recovery_transition():
    state = State(True, 0)
    for expected in (1, 2):
        decision = check(now_utc=NOW, evidence=healthy(), state=state, config=CONFIG)
        assert decision.maintenance_mode and not decision.allowed
        assert decision.healthy_streak == expected
        state = State(decision.maintenance_mode, decision.healthy_streak)
    decision = check(now_utc=NOW, evidence=healthy(), state=state, config=CONFIG)
    assert decision.allowed and not decision.maintenance_mode
    assert decision.transition == "recovered"
    assert check(now_utc=NOW, evidence=healthy(), state=State(False, 3), config=CONFIG).transition is None


def test_block_alert_is_transition_deduplicated_by_state_machine():
    broken = healthy(nt_provider="Rithmic")
    first = check(now_utc=NOW, evidence=broken, state=State(False, 3), config=CONFIG)
    repeat = check(now_utc=NOW, evidence=broken, state=State(True, 0), config=CONFIG)
    assert first.transition == "blocked"
    assert repeat.transition is None


def test_only_exact_simralph_canary_account_bypasses_maintenance():
    blocked = check(now_utc=NOW, evidence=healthy(nt_provider="Rithmic"), state=State(False, 3), config=CONFIG)
    assert not mod.entry_allowed(blocked, account_name=None)
    assert not mod.entry_allowed(blocked, account_name="simralph-test")
    assert mod.entry_allowed(blocked, account_name="SimRalph-Test")


def test_executor_cache_is_fail_closed_and_entry_gate_precedes_dispatch():
    source = (live_dir / "executor.py").read_text()
    assert 'reasons=("canonical_health_not_refreshed",)' in source
    # Two read sites: the run-loop risk-counter gate and the mandatory
    # dispatch-time gate inside _send_order_now (review repair #1).
    assert source.count("self._canonical_feed_entry_allowed(strategy)") == 2
    gate_at = source.index("self._canonical_feed_entry_allowed(strategy)")
    append_at = source.index("to_dispatch.append", gate_at)
    assert gate_at < append_at
    dispatch_window = source[gate_at:append_at]
    assert "_dbg_risk_blocked += 1" in dispatch_window
    assert '_dbg_risk_reasons[strategy.id] = "canonical_feed_unproven"' in dispatch_window
    assert "_record_canonical_feed_risk_block(strategy)" in dispatch_window
    assert "continue" in dispatch_window


def test_executor_gate_is_entry_only_and_watchdog_refreshes_after_stale_ticks():
    source = (live_dir / "executor.py").read_text()
    assert source.count("self._canonical_feed_entry_allowed(strategy)") == 2
    stale = source.index("await self._check_stale_ticks()")
    refresh = source.index("await self._refresh_canonical_feed_health()")
    assert stale < refresh
    # Separate guards prove a stale-detector exception cannot bypass the
    # fail-closed canonical refresh.
    between = source[stale:refresh]
    assert "except Exception" in between
    after_stale_guard = source[source.rfind("try:", 0, refresh):refresh]
    assert "await self._check_stale_ticks()" not in after_stale_guard
    flatten_start = source.index("def _flatten_with_verify")
    flatten_end = source.find("\n    def ", flatten_start + 1)
    flatten_source = source[flatten_start:None if flatten_end < 0 else flatten_end]
    assert "_canonical_feed_entry_allowed" not in flatten_source


def test_executor_source_compiles():
    import py_compile

    py_compile.compile(str(live_dir / "executor.py"), doraise=True)


def test_dispatch_time_gate_sits_at_send_order_now_entry_chokepoint():
    """Review repair #1: deferred next_bar_open entries re-check at dispatch."""
    source = (live_dir / "executor.py").read_text()
    start = source.index("async def _send_order_now")
    nxt = source.find("\n    async def ", start + 1)
    body = source[start: None if nxt < 0 else nxt]
    gate_at = body.index("self._canonical_feed_entry_allowed(strategy)")
    # On block: log the cached reason and return (dropping the pending entry).
    assert "canonical_feed_entry_block_at_dispatch" in body
    assert "_record_canonical_feed_risk_block(strategy)" in body
    # The gate precedes ANY broker/order work in the chokepoint.
    assert gate_at < body.index("self._execute_crosstrade")
    assert gate_at < body.index("self._execute_tradovate")
    # Both dispatch modes funnel through this chokepoint.
    assert 'await self._send_order_now(strategy, signal, mode="signal_close")' in source
    assert 'mode="next_bar_open"' in source


def test_gate_is_unreachable_from_exit_cancel_flatten_protect_reconcile_paths():
    """The gate exists only as its definition + the two entry call sites."""
    import re

    source = (live_dir / "executor.py").read_text()
    occurrences = [m.start() for m in re.finditer(r"_canonical_feed_entry_allowed", source)]
    assert len(occurrences) == 3  # def + run-loop gate + _send_order_now gate
    method_starts = [m.start() for m in re.finditer(r"\n    (?:async )?def ", source)]

    def enclosing_method(pos):
        start = max(s for s in method_starts if s < pos)
        end = source.index("(", start)
        return source[start:end].split("def ", 1)[1]

    owners = {enclosing_method(pos) for pos in occurrences}
    assert owners == {"_canonical_feed_entry_allowed"} or owners <= {
        "_canonical_feed_entry_allowed", "_send_order_now", "run",
    }
    for exit_owner in (
        "_flatten_with_verify", "_sl_reject_emergency_flatten",
        "_reconcile_positions", "_reconcile_followers_after_master_flatten",
        "_naked_bracket_response", "_handle_naked_bracket",
    ):
        assert exit_owner not in owners


def test_refresh_is_fail_closed_and_transition_notifies_once_per_transition():
    source = (live_dir / "executor.py").read_text()
    refresh_start = source.index("async def _refresh_canonical_feed_health")
    refresh_end = source.index("def _stale_tick_entry_block", refresh_start)
    refresh = source[refresh_start:refresh_end]
    assert "self._canonical_feed_gate_decision = blocked" in refresh
    assert "if decision.transition is not None:" in refresh
    assert "await self._notify_canonical_feed_transition(decision)" in refresh
    assert "await asyncio.to_thread(" in refresh
    assert 'severity = "CRITICAL" if blocked else "WARNING"' in refresh
    assert '"canonical_feed_health"' in refresh
    assert "dedup_minutes=60" in refresh
    assert 'source="engine/src/live/executor.py"' in refresh


def test_persistence_sql_uses_exactly_the_migration_state_columns():
    """Compare SQL identifiers, not substrings (``id`` appears in evidence)."""
    import re

    migration = (Path(__file__).resolve().parents[2] / "scripts/migrate_2026-08-13_canonical_feed_health.sql").read_text()
    table = re.search(
        r"CREATE TABLE IF NOT EXISTS canonical_feed_health_state\s*\((.*?)\n\);",
        migration,
        flags=re.DOTALL,
    )
    assert table, "canonical state table declaration is missing"
    declared_columns = set(re.findall(
        r"^\s*([a-z_]+)\s+(?:boolean|integer|timestamptz|text|jsonb)\b",
        table.group(1),
        flags=re.MULTILINE,
    ))

    refresh = (live_dir / "executor.py").read_text()
    insert = re.search(
        r"INSERT INTO canonical_feed_health_state\s*\((.*?)\)\s*VALUES",
        refresh,
        flags=re.DOTALL,
    )
    assert insert, "executor persistence INSERT is missing"
    inserted_columns = {
        identifier.lower()
        for identifier in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", insert.group(1))
    }
    assert inserted_columns == declared_columns
