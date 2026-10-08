"""Integration tests for the executor's _check_stale_ticks seam (#571 Ask #2).

The pure detector is covered by test_stale_tick_detector.py; this file covers the
ORCHESTRATION seam in executor._check_stale_ticks where the two blocking bugs in
PR #902's first cut lived and where the isolated tests could not reach:
  * the `text(...)` SQL builder must be imported (else NameError, swallowed by the
    method's broad except -> feature silently dead every recovery cycle), and
  * `should_fire` is async and MUST be awaited (an un-awaited coroutine is always
    truthy -> dedup fully bypassed).

Requires the real executor import (ib_async) — runs on the VPS venv.
"""
from __future__ import annotations

import asyncio
import contextlib
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import pytest

pytest.importorskip("ib_async")
pd = pytest.importorskip("pandas")

from src.live import executor as ex_mod  # noqa: E402
from src.live.executor import StrategyExecutor  # noqa: E402


def _bars_df(last_bar_utc):
    """Replicate the REAL md_feed.get_bars() return shape: a pd.DataFrame indexed
    by a UTC-naive DatetimeIndex (NOT a list of dicts). Using the true shape is
    load-bearing — a list-of-dicts stub would pass even against the broken
    `if bars: bars[-1].get(...)` extraction (Verifier-Fidelity)."""
    idx = pd.DatetimeIndex([pd.Timestamp(last_bar_utc).tz_localize(None)])
    return pd.DataFrame(
        {"Open": [1.0], "High": [1.0], "Low": [1.0], "Close": [1.0], "Volume": [1]},
        index=idx,
    )


def _make_executor(strategies, md_bars):
    ex = object.__new__(StrategyExecutor)
    ex.strategies = strategies
    ex._stale_tick_suspect_roots = set()
    ex._stale_tick_suspect_contracts = set()
    ex._stale_tick_suspect_counts = {}
    ex._stale_tick_suspect_contract_counts = {}
    ex._stale_tick_last_eval_utc = None
    ex._nt_contract_key_for_strategy = lambda s: f"{s.instrument_id.replace('.v.0', '')} 06-26"
    md = mock.MagicMock()
    md.is_ready.return_value = True
    # md_bars maps instrument_id -> last IBKR bar UTC datetime; return the real
    # DataFrame shape get_bars produces (empty DataFrame when absent).
    md.get_bars.side_effect = lambda inst, limit=1, include_in_progress=False: (
        _bars_df(md_bars[inst]) if inst in md_bars and md_bars[inst] is not None
        else pd.DataFrame()
    )
    ex.md_feed = md
    return ex


def _fake_get_db(rows):
    @contextlib.contextmanager
    def _cm():
        db = mock.MagicMock()
        db.execute.return_value.fetchall.return_value = rows
        yield db
    return _cm


def _row(instrument, last_tick_utc):
    return SimpleNamespace(instrument=instrument, last_tick_utc=last_tick_utc)


def _run(ex, rows, *, should_fire_ret=True, get_db=None):
    notify = mock.AsyncMock()
    ex._notify_stale_tick_suspect = notify
    sf = mock.AsyncMock(return_value=should_fire_ret)
    gdb = get_db if get_db is not None else _fake_get_db(rows)
    settings = SimpleNamespace(
        ralph_stale_tick_detection_enabled=True,
        ralph_stale_tick_nt_threshold_seconds=60.0,
        ralph_stale_tick_ibkr_fresh_max_age_seconds=60.0,
        ralph_stale_tick_persistence_probes=2,
    )
    with mock.patch.object(ex_mod, "get_db", gdb), \
         mock.patch("src.config.get_settings", return_value=settings), \
         mock.patch("src.live._alert_dedup.should_fire", sf):
        asyncio.run(ex._check_stale_ticks())
    return notify, sf


def test_first_stale_probe_tracks_suspect_but_does_not_page():
    # The first suspect probe should update executor state only. It must not page
    # or mutate dedup until the second consecutive stale probe.
    now = datetime.now(timezone.utc)
    ex = _make_executor(
        [SimpleNamespace(instrument_id="GC.v.0")],
        {"GC.v.0": now - timedelta(seconds=5)},
    )
    rows = [_row("GC 06-26", now - timedelta(seconds=300))]
    notify, sf = _run(ex, rows)
    assert notify.await_count == 0
    assert sf.await_count == 0                     # first suspect probe must not mutate dedup
    assert ex._stale_tick_suspect_roots == {"GC"}
    assert ex._stale_tick_suspect_counts == {"GC": 1}


def test_second_consecutive_stale_probe_sends_one_rollup_and_awaits_dedup():
    now = datetime.now(timezone.utc)
    ex = _make_executor(
        [SimpleNamespace(instrument_id="GC.v.0"), SimpleNamespace(instrument_id="NQ.v.0")],
        {
            "GC.v.0": now - timedelta(seconds=5),
            "NQ.v.0": now - timedelta(seconds=6),
        },
    )
    rows = [
        _row("GC 06-26", now - timedelta(seconds=300)),
        _row("NQ 06-26", now - timedelta(seconds=240)),
    ]
    notify, sf = _run(ex, rows)
    assert notify.await_count == 0
    assert sf.await_count == 0
    assert ex._stale_tick_suspect_roots == {"GC", "NQ"}
    assert ex._stale_tick_suspect_counts == {"GC": 1, "NQ": 1}

    notify, sf = _run(ex, rows)
    assert notify.await_count == 1
    assert sf.await_count == 1                     # proves the await (async should_fire)
    assert sf.await_args.args == ("stale_tick_suspect", "rollup")
    assert sf.await_args.kwargs == {"window_minutes": 30}
    assert ex._stale_tick_suspect_roots == {"GC", "NQ"}
    assert ex._stale_tick_suspect_contracts == {"GC 06-26", "NQ 06-26"}
    assert ex._stale_tick_suspect_counts == {"GC": 2, "NQ": 2}
    (findings, _thresh) = notify.await_args.args
    assert [f.root for f in findings] == ["GC", "NQ"]
    assert [f.nt_contract for f in findings] == ["GC 06-26", "NQ 06-26"]


def test_dedup_suppresses_persistent_rollup_repeat():
    now = datetime.now(timezone.utc)
    ex = _make_executor(
        [SimpleNamespace(instrument_id="GC.v.0")],
        {"GC.v.0": now - timedelta(seconds=5)},
    )
    rows = [_row("GC 06-26", now - timedelta(seconds=300))]
    notify, sf = _run(ex, rows)  # first suspect probe tracks only
    assert notify.await_count == 0
    assert sf.await_count == 0
    notify, sf = _run(ex, rows, should_fire_ret=False)  # dedup says "already fired"
    assert notify.await_count == 0                 # suppressed
    assert sf.await_count == 1                      # but the dedup WAS consulted+awaited
    assert ex._stale_tick_suspect_roots == {"GC"}   # suspect set still tracked
    assert ex._stale_tick_suspect_counts == {"GC": 2}


def test_cleared_root_resets_count_without_clearing_persistent_sibling():
    now = datetime.now(timezone.utc)
    ex = _make_executor(
        [SimpleNamespace(instrument_id="GC.v.0"), SimpleNamespace(instrument_id="NQ.v.0")],
        {
            "GC.v.0": now - timedelta(seconds=5),
            "NQ.v.0": now - timedelta(seconds=6),
        },
    )
    stale_rows = [
        _row("GC 06-26", now - timedelta(seconds=300)),
        _row("NQ 06-26", now - timedelta(seconds=240)),
    ]
    _run(ex, stale_rows)
    assert ex._stale_tick_suspect_counts == {"GC": 1, "NQ": 1}

    gc_cleared_rows = [
        _row("GC 06-26", now - timedelta(seconds=10)),
        _row("NQ 06-26", now - timedelta(seconds=240)),
    ]
    notify, sf = _run(ex, gc_cleared_rows)
    assert notify.await_count == 1
    assert sf.await_args.args == ("stale_tick_suspect", "rollup")
    assert ex._stale_tick_suspect_roots == {"NQ"}
    assert ex._stale_tick_suspect_counts == {"NQ": 2}


def test_fresh_heartbeat_no_alarm():
    now = datetime.now(timezone.utc)
    ex = _make_executor(
        [SimpleNamespace(instrument_id="GC.v.0")],
        {"GC.v.0": now - timedelta(seconds=5)},
    )
    rows = [_row("GC 06-26", now - timedelta(seconds=10))]  # fresh NT tick
    notify, sf = _run(ex, rows)
    assert notify.await_count == 0
    assert ex._stale_tick_suspect_roots == set()
    assert ex._stale_tick_suspect_counts == {}


def test_empty_heartbeats_failsafe_no_alarm():
    # Fail-safe seam: empty nt_tick_heartbeats (addon not deployed) -> zero alarms.
    now = datetime.now(timezone.utc)
    ex = _make_executor(
        [SimpleNamespace(instrument_id="GC.v.0")],
        {"GC.v.0": now - timedelta(seconds=5)},
    )
    notify, sf = _run(ex, rows=[])
    assert notify.await_count == 0
    assert ex._stale_tick_suspect_roots == set()


def test_db_query_failure_is_failsafe_silent():
    # A DB error must not crash the recovery loop and must not fire an alarm.
    now = datetime.now(timezone.utc)
    ex = _make_executor(
        [SimpleNamespace(instrument_id="GC.v.0")],
        {"GC.v.0": now - timedelta(seconds=5)},
    )

    @contextlib.contextmanager
    def _boom():
        raise RuntimeError("db down")
        yield  # pragma: no cover

    notify, sf = _run(ex, rows=[], get_db=_boom)
    assert notify.await_count == 0  # no crash, no alarm


def test_stale_tick_entry_gate_default_off_fail_open():
    ex = object.__new__(StrategyExecutor)
    ex._stale_tick_suspect_roots = {"GC"}
    ex._stale_tick_suspect_contracts = {"GC 06-26"}
    ex._nt_contract_key_for_strategy = lambda _s: "GC 06-26"
    strategy = SimpleNamespace(id=1, instrument_id="GC.v.0", live_instrument_id=None)
    with mock.patch("src.config.get_settings", return_value=SimpleNamespace()):
        assert ex._stale_tick_entry_block(strategy) is None


def _gate_settings(**overrides):
    """Armed-gate settings, shaped like the #1437 production defaults."""
    base = dict(
        ralph_stale_tick_entry_gate_enabled=True,
        ralph_stale_tick_entry_gate_roots="GC,MGC",
        ralph_stale_tick_persistence_probes=2,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _gate_executor(contract, *, suspect_contracts, probes_seen, eval_age_s=0.0):
    ex = object.__new__(StrategyExecutor)
    ex._stale_tick_suspect_roots = {c.split(" ")[0] for c in suspect_contracts}
    ex._stale_tick_suspect_contracts = set(suspect_contracts)
    ex._stale_tick_suspect_contract_counts = {c: probes_seen for c in suspect_contracts}
    ex._stale_tick_last_eval_utc = datetime.now(timezone.utc) - timedelta(seconds=eval_age_s)
    ex._nt_contract_key_for_strategy = lambda _s: contract
    return ex


def test_stale_tick_entry_gate_blocks_exact_suspect_contract_only():
    ex = object.__new__(StrategyExecutor)
    ex._stale_tick_suspect_roots = {"SI"}
    ex._stale_tick_suspect_contracts = {"SI 07-26"}
    ex._stale_tick_suspect_contract_counts = {"SI 07-26": 2}
    ex._stale_tick_last_eval_utc = datetime.now(timezone.utc)
    strategy = SimpleNamespace(id=1, instrument_id="SI.v.0", live_instrument_id=None)
    # Fleet-wide scope so this test stays about CONTRACT matching, not #1437 scoping.
    with mock.patch("src.config.get_settings", return_value=_gate_settings(ralph_stale_tick_entry_gate_roots="*")):
        ex._nt_contract_key_for_strategy = lambda _s: "SI 09-26"
        assert ex._stale_tick_entry_block(strategy) is None
        ex._nt_contract_key_for_strategy = lambda _s: "SI 07-26"
        assert ex._stale_tick_entry_block(strategy) == "stale_tick_suspect"


def test_stale_tick_entry_gate_unresolved_contract_is_unknown_not_root_blocked():
    ex = object.__new__(StrategyExecutor)
    ex._stale_tick_suspect_roots = {"SI"}
    ex._stale_tick_suspect_contracts = set()
    ex._stale_tick_suspect_contract_counts = {}
    ex._stale_tick_last_eval_utc = None
    ex._nt_contract_key_for_strategy = lambda _s: ""
    strategy = SimpleNamespace(id=1, instrument_id="SI.v.0", live_instrument_id=None)
    with mock.patch("src.config.get_settings", return_value=_gate_settings(ralph_stale_tick_entry_gate_roots="*")):
        assert ex._stale_tick_entry_block(strategy) is None


# --------------------------------------------------------------------------
# #1437 — arming the gate: persistence, scope, and the exit/flatten boundary.
# --------------------------------------------------------------------------


def test_entry_gate_requires_persistence_across_probes_end_to_end():
    """A single-probe suspect must NOT block; the second consecutive one does.

    Driven through the real _check_stale_ticks seam so the contract-persistence
    counter is the one production maintains, not a hand-set fixture. #571 applied
    persistence to the ALERT only — #1437's body assumed the gate had it too.
    """
    now = datetime.now(timezone.utc)
    ex = _make_executor(
        [SimpleNamespace(instrument_id="GC.v.0")],
        {"GC.v.0": now - timedelta(seconds=5)},
    )
    rows = [_row("GC 06-26", now - timedelta(seconds=300))]
    strategy = SimpleNamespace(id=7, instrument_id="GC.v.0", live_instrument_id=None)

    _run(ex, rows)  # probe 1
    assert ex._stale_tick_suspect_contract_counts == {"GC 06-26": 1}
    with mock.patch("src.config.get_settings", return_value=_gate_settings()):
        assert ex._stale_tick_entry_block(strategy) is None, "1 probe must not block a live entry"

    _run(ex, rows)  # probe 2 — now persisted
    assert ex._stale_tick_suspect_contract_counts == {"GC 06-26": 2}
    with mock.patch("src.config.get_settings", return_value=_gate_settings()):
        assert ex._stale_tick_entry_block(strategy) == "stale_tick_suspect"


def test_entry_gate_contract_persistence_resets_when_the_feed_recovers():
    now = datetime.now(timezone.utc)
    ex = _make_executor(
        [SimpleNamespace(instrument_id="GC.v.0")],
        {"GC.v.0": now - timedelta(seconds=5)},
    )
    stale = [_row("GC 06-26", now - timedelta(seconds=300))]
    _run(ex, stale)
    _run(ex, stale)
    assert ex._stale_tick_suspect_contract_counts == {"GC 06-26": 2}

    _run(ex, [_row("GC 06-26", now - timedelta(seconds=5))])  # feed recovered
    assert ex._stale_tick_suspect_contract_counts == {}
    strategy = SimpleNamespace(id=7, instrument_id="GC.v.0", live_instrument_id=None)
    with mock.patch("src.config.get_settings", return_value=_gate_settings()):
        assert ex._stale_tick_entry_block(strategy) is None


def test_entry_gate_scope_leaves_out_of_scope_root_observe_only(caplog):
    """An ES suspect under the metals-only default logs but never blocks."""
    ex = _gate_executor("ES 09-26", suspect_contracts={"ES 09-26"}, probes_seen=5)
    strategy = SimpleNamespace(id=11, instrument_id="ES.v.0", live_instrument_id=None)
    with caplog.at_level("WARNING"), \
         mock.patch("src.config.get_settings", return_value=_gate_settings()):
        assert ex._stale_tick_entry_block(strategy) is None
    text = caplog.text
    assert "stale_tick_entry_gate_would_block" in text
    assert "entry ALLOWED" in text
    assert "stale_tick_entry_gate_block:" not in text


def test_entry_gate_scope_blocks_a_scoped_metal(caplog):
    ex = _gate_executor("MGC 08-26", suspect_contracts={"MGC 08-26"}, probes_seen=2)
    strategy = SimpleNamespace(id=12, instrument_id="MGC.v.0", live_instrument_id=None)
    with caplog.at_level("WARNING"), \
         mock.patch("src.config.get_settings", return_value=_gate_settings()):
        assert ex._stale_tick_entry_block(strategy) == "stale_tick_suspect"
    assert "stale_tick_entry_gate_block:" in caplog.text
    assert "stale_tick_entry_gate_would_block" not in caplog.text


def test_entry_gate_wildcard_and_empty_scope_are_fleet_wide():
    strategy = SimpleNamespace(id=13, instrument_id="ES.v.0", live_instrument_id=None)
    for scope in ("*", "", None):
        ex = _gate_executor("ES 09-26", suspect_contracts={"ES 09-26"}, probes_seen=2)
        with mock.patch(
            "src.config.get_settings",
            return_value=_gate_settings(ralph_stale_tick_entry_gate_roots=scope),
        ):
            assert ex._stale_tick_entry_block(strategy) == "stale_tick_suspect", scope


def test_entry_gate_disabled_flag_still_fails_open():
    ex = _gate_executor("GC 08-26", suspect_contracts={"GC 08-26"}, probes_seen=9)
    strategy = SimpleNamespace(id=14, instrument_id="GC.v.0", live_instrument_id=None)
    with mock.patch(
        "src.config.get_settings",
        return_value=_gate_settings(ralph_stale_tick_entry_gate_enabled=False),
    ):
        assert ex._stale_tick_entry_block(strategy) is None


def test_config_defaults_arm_the_gate_metals_only():
    """#1437 Ask #3: the money path ships ARMED, scoped to the soaked roots."""
    from src.config import Settings

    fields = getattr(Settings, "model_fields", None) or Settings.__fields__
    assert fields["ralph_stale_tick_entry_gate_enabled"].default is True
    scope = fields["ralph_stale_tick_entry_gate_roots"].default
    assert {p.strip() for p in scope.split(",")} == {"GC", "MGC"}
    # Persistence must remain >= 2 probes: the gate now depends on it.
    assert int(fields["ralph_stale_tick_persistence_probes"].default) >= 2


def test_entry_gate_cannot_reach_an_exit_or_a_flatten():
    """#1437 Ask #4: the gate is structurally entry-only.

    Two independent proofs:
      a) a seat holding a position never even generates a signal, so the gate is
         unreachable while there is anything to exit; and
      b) the ONLY call site sits between generate_signal and to_dispatch.append
         in the entry loop, and the flatten path never references the gate.
    """
    import inspect

    # (a) behavioural — a seat with an open position short-circuits before the gate.
    ex = object.__new__(StrategyExecutor)
    held = SimpleNamespace(id=21, instrument_id="GC.v.0", live_instrument_id=None, current_position=1)
    assert asyncio.run(ex.generate_signal(held)) is None

    # (b) structural — one call site, inside the entry branch, none in flatten.
    lines = inspect.getsource(ex_mod).splitlines()
    call_sites = [
        i for i, line in enumerate(lines)
        if "_stale_tick_entry_block(" in line and "def _stale_tick_entry_block" not in line
    ]
    assert len(call_sites) == 1, f"expected exactly one gate call site, found {len(call_sites)}"
    site = call_sites[0]
    window = "\n".join(lines[max(0, site - 20):site + 20])
    assert "await self.generate_signal(strategy)" in window
    assert "to_dispatch.append" in window

    flatten_src = inspect.getsource(StrategyExecutor._flatten_with_verify)
    assert "_stale_tick_entry_block" not in flatten_src


def test_entry_gate_expires_a_verdict_nobody_reconfirmed(caplog):
    """A suspect set from a detector run that stopped happening must not gate.

    Cross-vendor review finding on PR #1536: the armed gate read a suspect set
    that no longer had to be re-confirmed, so a wedged recovery loop could
    phantom-disable a seat indefinitely (#476/#550 class).
    """
    fresh = _gate_executor("GC 08-26", suspect_contracts={"GC 08-26"}, probes_seen=3)
    stale = _gate_executor(
        "GC 08-26", suspect_contracts={"GC 08-26"}, probes_seen=3,
        eval_age_s=ex_mod._STALE_TICK_EVAL_MAX_AGE_S + 1,
    )
    never = _gate_executor("GC 08-26", suspect_contracts={"GC 08-26"}, probes_seen=3)
    never._stale_tick_last_eval_utc = None
    strategy = SimpleNamespace(id=31, instrument_id="GC.v.0", live_instrument_id=None)
    with caplog.at_level("WARNING"), \
         mock.patch("src.config.get_settings", return_value=_gate_settings()):
        assert fresh._stale_tick_entry_block(strategy) == "stale_tick_suspect"
        assert stale._stale_tick_entry_block(strategy) is None
        assert never._stale_tick_entry_block(strategy) is None
    assert caplog.text.count("stale_tick_entry_gate_eval_stale") == 2


def test_heartbeat_query_failure_clears_standing_suspects():
    """Fail-open: a DB error must drop the suspect set, not freeze it armed."""
    now = datetime.now(timezone.utc)
    ex = _make_executor(
        [SimpleNamespace(instrument_id="GC.v.0")],
        {"GC.v.0": now - timedelta(seconds=5)},
    )
    rows = [_row("GC 06-26", now - timedelta(seconds=300))]
    _run(ex, rows)
    _run(ex, rows)
    assert ex._stale_tick_suspect_contracts == {"GC 06-26"}

    @contextlib.contextmanager
    def _boom():
        raise RuntimeError("db down")
        yield  # pragma: no cover

    _run(ex, rows=[], get_db=_boom)
    assert ex._stale_tick_suspect_contracts == set()
    assert ex._stale_tick_suspect_contract_counts == {}
    assert ex._stale_tick_last_eval_utc is None
    strategy = SimpleNamespace(id=32, instrument_id="GC.v.0", live_instrument_id=None)
    ex._nt_contract_key_for_strategy = lambda _s: "GC 06-26"
    with mock.patch("src.config.get_settings", return_value=_gate_settings()):
        assert ex._stale_tick_entry_block(strategy) is None


def test_disabled_detector_and_empty_seat_list_clear_standing_suspects():
    now = datetime.now(timezone.utc)
    for disable_via in ("detection_off", "no_strategies"):
        ex = _make_executor(
            [SimpleNamespace(instrument_id="GC.v.0")],
            {"GC.v.0": now - timedelta(seconds=5)},
        )
        rows = [_row("GC 06-26", now - timedelta(seconds=300))]
        _run(ex, rows)
        assert ex._stale_tick_suspect_contracts == {"GC 06-26"}, disable_via

        settings = SimpleNamespace(
            ralph_stale_tick_detection_enabled=(disable_via != "detection_off"),
            ralph_stale_tick_nt_threshold_seconds=60.0,
            ralph_stale_tick_ibkr_fresh_max_age_seconds=60.0,
            ralph_stale_tick_persistence_probes=2,
        )
        if disable_via == "no_strategies":
            ex.strategies = []
        with mock.patch.object(ex_mod, "get_db", _fake_get_db(rows)), \
             mock.patch("src.config.get_settings", return_value=settings), \
             mock.patch("src.live._alert_dedup.should_fire", mock.AsyncMock(return_value=True)):
            asyncio.run(ex._check_stale_ticks())
        assert ex._stale_tick_suspect_contracts == set(), disable_via
        assert ex._stale_tick_last_eval_utc is None, disable_via


def test_malformed_wildcard_scope_does_not_silently_go_fleet_wide():
    """`*` is a TOKEN, not a substring — "GC,*oops" must stay metals-only.

    Cross-vendor review finding on PR #1536: substring matching turned any typo
    containing an asterisk into a fleet-wide arming.
    """
    scope = "GC,*oops"
    es = _gate_executor("ES 09-26", suspect_contracts={"ES 09-26"}, probes_seen=2)
    gc = _gate_executor("GC 08-26", suspect_contracts={"GC 08-26"}, probes_seen=2)
    es_strategy = SimpleNamespace(id=41, instrument_id="ES.v.0", live_instrument_id=None)
    gc_strategy = SimpleNamespace(id=42, instrument_id="GC.v.0", live_instrument_id=None)
    with mock.patch(
        "src.config.get_settings",
        return_value=_gate_settings(ralph_stale_tick_entry_gate_roots=scope),
    ):
        assert es._stale_tick_entry_block(es_strategy) is None
        assert gc._stale_tick_entry_block(gc_strategy) == "stale_tick_suspect"


def test_settings_missing_new_attrs_fall_back_to_the_shipped_defaults():
    """Pinned, deliberate behaviour for a settings object predating #1437.

    `enabled` absent -> never gates (the gate cannot arm itself). `enabled` set
    but `roots`/`persistence` absent -> the SHIPPED defaults apply (metals-only,
    2 probes), so a partial settings shape can never be WIDER than production.
    """
    strategy = SimpleNamespace(id=51, instrument_id="GC.v.0", live_instrument_id=None)

    gc = _gate_executor("GC 08-26", suspect_contracts={"GC 08-26"}, probes_seen=2)
    with mock.patch("src.config.get_settings", return_value=SimpleNamespace()):
        assert gc._stale_tick_entry_block(strategy) is None  # enabled absent -> off

    gc = _gate_executor("GC 08-26", suspect_contracts={"GC 08-26"}, probes_seen=2)
    with mock.patch(
        "src.config.get_settings",
        return_value=SimpleNamespace(ralph_stale_tick_entry_gate_enabled=True),
    ):
        assert gc._stale_tick_entry_block(strategy) == "stale_tick_suspect"

    es = _gate_executor("ES 09-26", suspect_contracts={"ES 09-26"}, probes_seen=2)
    es_strategy = SimpleNamespace(id=52, instrument_id="ES.v.0", live_instrument_id=None)
    with mock.patch(
        "src.config.get_settings",
        return_value=SimpleNamespace(ralph_stale_tick_entry_gate_enabled=True),
    ):
        assert es._stale_tick_entry_block(es_strategy) is None  # never wider than default

    one_probe = _gate_executor("GC 08-26", suspect_contracts={"GC 08-26"}, probes_seen=1)
    with mock.patch(
        "src.config.get_settings",
        return_value=SimpleNamespace(ralph_stale_tick_entry_gate_enabled=True),
    ):
        assert one_probe._stale_tick_entry_block(strategy) is None  # default 2 probes


def test_unexpected_evaluation_failure_clears_standing_suspects():
    """Round-2 review finding: an exception BEFORE the inner guards left the
    previous verdict armed for up to _STALE_TICK_EVAL_MAX_AGE_S."""
    now = datetime.now(timezone.utc)
    ex = _make_executor(
        [SimpleNamespace(instrument_id="GC.v.0")],
        {"GC.v.0": now - timedelta(seconds=5)},
    )
    rows = [_row("GC 06-26", now - timedelta(seconds=300))]
    _run(ex, rows)
    _run(ex, rows)
    assert ex._stale_tick_suspect_contracts == {"GC 06-26"}
    assert ex._stale_tick_last_eval_utc is not None

    async def _boom():
        raise RuntimeError("settings blew up")

    ex._check_stale_ticks_impl = _boom
    with pytest.raises(RuntimeError):
        asyncio.run(ex._check_stale_ticks())
    assert ex._stale_tick_suspect_contracts == set()
    assert ex._stale_tick_suspect_contract_counts == {}
    assert ex._stale_tick_last_eval_utc is None

    strategy = SimpleNamespace(id=61, instrument_id="GC.v.0", live_instrument_id=None)
    ex._nt_contract_key_for_strategy = lambda _s: "GC 06-26"
    with mock.patch("src.config.get_settings", return_value=_gate_settings()):
        assert ex._stale_tick_entry_block(strategy) is None


def test_gate_scope_naming_no_live_seat_warns_once(caplog):
    """Round-2 review finding: a bogus scope ("GCC") silently gates nothing."""
    now = datetime.now(timezone.utc)
    ex = _make_executor(
        [SimpleNamespace(instrument_id="GC.v.0", live_instrument_id=None)],
        {"GC.v.0": now - timedelta(seconds=5)},
    )
    settings = SimpleNamespace(
        ralph_stale_tick_detection_enabled=True,
        ralph_stale_tick_nt_threshold_seconds=60.0,
        ralph_stale_tick_ibkr_fresh_max_age_seconds=60.0,
        ralph_stale_tick_persistence_probes=2,
        ralph_stale_tick_entry_gate_enabled=True,
        ralph_stale_tick_entry_gate_roots="GCC",
    )
    rows = [_row("GC 06-26", now - timedelta(seconds=300))]
    with caplog.at_level("WARNING"):
        for _ in range(3):
            with mock.patch.object(ex_mod, "get_db", _fake_get_db(rows)), \
                 mock.patch("src.config.get_settings", return_value=settings), \
                 mock.patch("src.live._alert_dedup.should_fire", mock.AsyncMock(return_value=True)), \
                 mock.patch.object(ex, "_notify_stale_tick_suspect", mock.AsyncMock()):
                asyncio.run(ex._check_stale_ticks())
    assert caplog.text.count("stale_tick_entry_gate_scope_unmatched") == 1
    assert "GCC" in caplog.text

    # A scope that DOES match a live seat stays quiet.
    caplog.clear()
    settings.ralph_stale_tick_entry_gate_roots = "GC"
    with caplog.at_level("WARNING"):
        with mock.patch.object(ex_mod, "get_db", _fake_get_db(rows)), \
             mock.patch("src.config.get_settings", return_value=settings), \
             mock.patch("src.live._alert_dedup.should_fire", mock.AsyncMock(return_value=True)), \
             mock.patch.object(ex, "_notify_stale_tick_suspect", mock.AsyncMock()):
            asyncio.run(ex._check_stale_ticks())
    assert "stale_tick_entry_gate_scope_unmatched" not in caplog.text


# ── #1537: freeze-mode plumbing through the executor ────────────────────────

def _window_row(
    instrument, last_tick_utc, *, now, tick_count, min_lag_s, wall_s=585.0,
    source=None, provider=None,
):
    """A heartbeat row carrying the #1537 window-aggregate columns."""
    return SimpleNamespace(
        instrument=instrument,
        last_tick_utc=last_tick_utc,
        first_last_tick_utc=last_tick_utc - timedelta(seconds=wall_s),
        first_received_at=now - timedelta(seconds=wall_s),
        last_received_at=now,
        tick_count=tick_count,
        samples=40,
        min_lag_s=min_lag_s,
        source=source,
        provider=provider,
    )


def test_stale_finding_survives_a_row_without_the_window_columns():
    # The window is diagnostic. A row shape that lacks its columns must degrade
    # that instrument to mode=unknown, NOT raise into the heartbeat-query except
    # — which clears the suspect set and silently unarms the gate fleet-wide.
    now = datetime.now(timezone.utc)
    ex = _make_executor(
        [SimpleNamespace(instrument_id="GC.v.0")],
        {"GC.v.0": now - timedelta(seconds=5)},
    )
    rows = [_row("GC 06-26", now - timedelta(seconds=300))]
    _run(ex, rows)
    assert ex._stale_tick_suspect_roots == {"GC"}


def test_executor_labels_the_delayed_feed_shape_end_to_end():
    # The 2026-07-23/24 shape: clock advancing 1:1, ticks flowing, never within
    # 60s of real time. Two probes so the finding reaches the notify payload.
    now = datetime.now(timezone.utc)
    ex = _make_executor(
        [SimpleNamespace(instrument_id="ES.v.0")],
        {"ES.v.0": now - timedelta(seconds=5)},
    )
    rows = [
        _window_row(
            "ES 06-26", now - timedelta(seconds=600),
            now=now, tick_count=2370, min_lag_s=598.0,
        )
    ]
    _run(ex, rows)
    notify, _ = _run(ex, rows)
    assert notify.await_count == 1
    findings = notify.await_args[0][0]
    assert [f.mode for f in findings] == ["delayed"]


def test_executor_propagates_latest_heartbeat_source_to_alert():
    """#1977: a pre-fill alert must identify the affected NT connection."""
    now = datetime.now(timezone.utc)
    ex = _make_executor(
        [SimpleNamespace(instrument_id="QM.v.0")],
        {"QM.v.0": now - timedelta(seconds=5)},
    )
    ex._nt_contract_key_for_strategy = lambda _strategy: "QM 10-26"
    rows = [
        _window_row(
            "QM 10-26", now - timedelta(seconds=420), now=now,
            tick_count=0, min_lag_s=360.0,
            source="nt_marketdata", provider="IBKR",
        )
    ]

    _run(ex, rows)
    notify, _ = _run(ex, rows)
    finding = notify.await_args[0][0][0]

    assert finding.nt_contract == "QM 10-26"
    assert finding.source == "nt_marketdata"
    assert finding.provider == "IBKR"


def test_executor_query_uses_newest_row_provenance_without_older_fallback():
    """A newest NULL provider is unknown, not ownership borrowed from history."""
    import inspect

    source = inspect.getsource(StrategyExecutor._check_stale_ticks_impl)
    assert "(ARRAY_AGG(source ORDER BY received_at DESC))[1] AS source" in source
    assert "(ARRAY_AGG(provider ORDER BY received_at DESC))[1] AS provider" in source
    assert "FILTER (WHERE source IS NOT NULL)" not in source
    assert "FILTER (WHERE provider IS NOT NULL)" not in source


def test_executor_labels_a_dead_contract_frozen_not_delayed():
    # GC AUG26 after the 2026-08-06 roll: still published, zero prints, clock
    # pinned hours back. Must read FROZEN — the roll is the runbook, not the feed.
    now = datetime.now(timezone.utc)
    ex = _make_executor(
        [SimpleNamespace(instrument_id="GC.v.0")],
        {"GC.v.0": now - timedelta(seconds=5)},
    )
    frozen_at = now - timedelta(seconds=61_345)
    rows = [
        SimpleNamespace(
            instrument="GC 06-26",
            last_tick_utc=frozen_at,
            first_last_tick_utc=frozen_at,
            first_received_at=now - timedelta(seconds=585),
            last_received_at=now,
            tick_count=0,
            samples=40,
            min_lag_s=60_760.0,
        )
    ]
    _run(ex, rows)
    notify, _ = _run(ex, rows)
    findings = notify.await_args[0][0]
    assert [f.mode for f in findings] == ["frozen"]


# ── #1591 canonical feed-health cache integration ──────────────────────────

def test_canonical_feed_cache_starts_blocked_and_exact_canary_only_bypasses():
    from src.live.canonical_feed_gate import CanonicalFeedGateDecision

    ex = object.__new__(StrategyExecutor)
    ordinary = SimpleNamespace(
        id=7,
        broker_account_name="SimRalph-Test-2",
        instrument_id="GC.v.0",
        is_enabled=True,
    )
    canary = SimpleNamespace(broker_account_name="SimRalph-Test")
    ex.strategies = [ordinary]
    ex._nt_contract_key_for_strategy = lambda strategy: "GC 08-26"
    assert not ex._canonical_feed_entry_allowed(ordinary)
    assert ex._canonical_feed_entry_allowed(canary)
    # Merely replacing the verdict is insufficient: a healthy cache also needs
    # a fresh monotonic timestamp and exact fleet binding from the watchdog.
    ex._canonical_feed_gate_decision = CanonicalFeedGateDecision(True, False, 3, ())
    assert not ex._canonical_feed_entry_allowed(ordinary)
    ex._canonical_feed_healthy_evaluated_mono = time.monotonic()
    ex._canonical_feed_healthy_fleet = frozenset({(7, "GC 08-26")})
    ex._canonical_feed_healthy_cache_ttl = 45.0
    assert ex._canonical_feed_entry_allowed(ordinary)


def test_canonical_feed_refresh_exception_transitions_once_and_notifies_critical():
    from src.live.canonical_feed_gate import CanonicalFeedGateDecision

    ex = object.__new__(StrategyExecutor)
    ex._canonical_feed_gate_decision = CanonicalFeedGateDecision(True, False, 3, ())
    notify = mock.AsyncMock()
    ex._notify_canonical_feed_transition = notify
    with mock.patch("src.config.get_settings", side_effect=RuntimeError("settings down")):
        asyncio.run(ex._refresh_canonical_feed_health())
    decision = ex._canonical_feed_gate_decision
    assert decision.maintenance_mode
    assert not decision.allowed
    assert decision.transition == "blocked"
    assert "canonical_health_refresh_failed" in decision.reasons
    assert notify.await_count == 1
    assert notify.await_args.args[0].transition == "blocked"

    # A blocked cache stays blocked; repeated refresh failures are not a page
    # storm and must not manufacture a second transition.
    with mock.patch("src.config.get_settings", side_effect=RuntimeError("settings down")):
        asyncio.run(ex._refresh_canonical_feed_health())
    assert notify.await_count == 1


# ── #2088: 2026-10-02 replay — the armed gate must not flap open on UNKNOWN probes ──
# MGC 12-26's NT clock was frozen ~8h while the IBKR reference age alternated
# ~30s / ~61s (in-progress bars are indexed by bar START). Each UNKNOWN probe
# used to reset the persistence count, so the gate sat at probes=1/2 and let
# sid 1264's entry into the frozen feed. #2140's retain_unconfirmed_suspects
# fixed the mechanism; this pins the exact incident shape.


def _mgc_executor(now):
    """One MGC seat on MGC 12-26, its IBKR reference controllable per probe."""
    bars = {"MGC.v.0": now - timedelta(seconds=30)}
    ex = _make_executor([SimpleNamespace(instrument_id="MGC.v.0")], bars)
    ex._nt_contract_key_for_strategy = lambda _s: "MGC 12-26"
    strategy = SimpleNamespace(id=1264, instrument_id="MGC.v.0", live_instrument_id=None)
    return ex, bars, strategy


def _gate(ex, strategy):
    with mock.patch("src.config.get_settings", return_value=_gate_settings()):
        return ex._stale_tick_entry_block(strategy)


def test_2088_alternating_unknown_ibkr_reference_does_not_reset_gate_persistence():
    now = datetime.now(timezone.utc)
    ex, bars, strategy = _mgc_executor(now)
    frozen = [_row("MGC DEC26", now - timedelta(hours=8))]

    _run(ex, frozen)  # confirmed stale #1
    assert _gate(ex, strategy) is None  # a single probe never blocks

    bars["MGC.v.0"] = now - timedelta(seconds=61)  # IBKR reference unproven
    _run(ex, frozen)
    assert ex._stale_tick_suspect_contract_counts == {"MGC 12-26": 1}  # held, not reset

    bars["MGC.v.0"] = now - timedelta(seconds=30)
    _run(ex, frozen)  # confirmed stale #2 -> persisted
    assert _gate(ex, strategy) == "stale_tick_suspect"

    for _ in range(3):  # the flap continues; the block must hold every cycle
        bars["MGC.v.0"] = now - timedelta(seconds=61)
        _run(ex, frozen)
        assert _gate(ex, strategy) == "stale_tick_suspect"
        bars["MGC.v.0"] = now - timedelta(seconds=30)
        _run(ex, frozen)
        assert _gate(ex, strategy) == "stale_tick_suspect"

    # Positive recovery (NT prints again while IBKR is fresh) still re-opens it.
    _run(ex, [_row("MGC DEC26", now - timedelta(seconds=2))])
    assert _gate(ex, strategy) is None
