"""#2140 — stale-tick entry gate scope: sustained freezes gate every root.

On 2026-10-08 the NinjaTrader feed froze fleet-wide from ~09:00 UTC. The armed
gate (#1437) only covered GC/MGC, so NG/ZB copier-source seats logged
`stale_tick_entry_gate_would_block … entry ALLOWED`, filled at the frozen sim
price, and the Apex Copier copied those absolute bracket prices onto the prop
followers (wrong stops, one rejected, followers unprotected ~90 min).

Two defects, two sets of tests:

1. SCOPE — a persisted suspect whose NT clock has been frozen for at least
   `ralph_stale_tick_entry_gate_sustained_freeze_seconds` now gates EVERY root.
   Short thin-contract gaps (the #1437 false-block worry) stay observe-only, and
   an `intermittent` verdict never gates out of scope.
2. SLIP-THROUGH — the detector's "IBKR proven fresh" check ages the in-progress
   1m bar by its OPEN timestamp, so a probe in the first seconds of a minute
   sees every not-yet-printed instrument as >60s old and returns no finding.
   That inconclusive probe used to DROP the contract and reset its persistence
   counter, so an entry landing before the next probe passed silently (the
   16:19:13 re-entries of 1315/1326) or as probe_pending. A suspect is now kept
   across an inconclusive probe while its own NT heartbeat is still stale, and
   cleared only by a fresh NT tick, a missing heartbeat, or the existing
   fail-open paths.
"""
from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import pytest

from src.live.stale_tick_detector import (
    FREEZE_MODE_DELAYED,
    FREEZE_MODE_FROZEN,
    FREEZE_MODE_INTERMITTENT,
    FREEZE_MODE_UNKNOWN,
    is_sustained_freeze,
    retain_unconfirmed_suspects,
)

NOW = datetime(2026, 10, 8, 14, 45, 17, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Pure helpers (stdlib-only, run anywhere).
# ---------------------------------------------------------------------------


def test_sustained_freeze_requires_age_at_or_above_threshold():
    assert is_sustained_freeze(20697.0, FREEZE_MODE_FROZEN, 900.0) is True
    assert is_sustained_freeze(900.0, FREEZE_MODE_FROZEN, 900.0) is True
    # A thin overnight NG gap the classifier labels frozen at 63-300s must not gate.
    assert is_sustained_freeze(299.0, FREEZE_MODE_FROZEN, 900.0) is False


def test_sustained_freeze_is_mode_agnostic_except_intermittent():
    # 2026-10-08 10:48Z: NG mid-freeze at 6488s flipped to mode=unknown (too few
    # heartbeat samples). It is still a sustained freeze.
    assert is_sustained_freeze(6488.0, FREEZE_MODE_UNKNOWN, 900.0) is True
    assert is_sustained_freeze(1200.0, FREEZE_MODE_DELAYED, 900.0) is True
    # `intermittent` means the clock recovered inside the window: never sustained.
    assert is_sustained_freeze(5000.0, FREEZE_MODE_INTERMITTENT, 900.0) is False


def test_sustained_freeze_threshold_zero_or_bad_input_disables():
    assert is_sustained_freeze(20697.0, FREEZE_MODE_FROZEN, 0.0) is False
    assert is_sustained_freeze(20697.0, FREEZE_MODE_FROZEN, -1.0) is False
    assert is_sustained_freeze(None, FREEZE_MODE_FROZEN, 900.0) is False


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), "nan", "garbage", None])
def test_non_finite_threshold_fails_toward_gating_not_disabled(bad):
    """#2140 review: nan/inf thresholds silently disabled the widening."""
    assert is_sustained_freeze(20697.0, FREEZE_MODE_FROZEN, bad) is True
    # ...and fall back to the 900s default, not to "block everything".
    assert is_sustained_freeze(300.0, FREEZE_MODE_FROZEN, bad) is False


def test_non_finite_age_never_raises():
    assert is_sustained_freeze(float("nan"), FREEZE_MODE_FROZEN, 900.0) is False
    assert is_sustained_freeze("garbage", FREEZE_MODE_FROZEN, 900.0) is False
    assert is_sustained_freeze(float("inf"), FREEZE_MODE_FROZEN, 900.0) is True
    assert is_sustained_freeze(float("inf"), FREEZE_MODE_INTERMITTENT, 900.0) is False


def test_retain_keeps_previous_suspect_while_its_nt_clock_is_still_stale():
    kept = retain_unconfirmed_suspects(
        now_utc=NOW,
        previous_contracts={"NG 11-26"},
        confirmed_contracts=set(),
        tracked_contracts={"NG 11-26"},
        nt_last_tick_utc={"NG NOV26": NOW - timedelta(seconds=20697)},
        nt_stale_threshold_s=60.0,
    )
    assert set(kept) == {"NG 11-26"}
    assert kept["NG 11-26"] == pytest.approx(20697.0)


def test_retain_drops_on_fresh_tick_missing_heartbeat_or_untracked_contract():
    common = dict(now_utc=NOW, confirmed_contracts=set(), nt_stale_threshold_s=60.0)
    # NT printed again -> recovered.
    assert retain_unconfirmed_suspects(
        previous_contracts={"NG 11-26"}, tracked_contracts={"NG 11-26"},
        nt_last_tick_utc={"NG 11-26": NOW - timedelta(seconds=5)}, **common,
    ) == {}
    # Heartbeat missing -> UNKNOWN, fail open.
    assert retain_unconfirmed_suspects(
        previous_contracts={"NG 11-26"}, tracked_contracts={"NG 11-26"},
        nt_last_tick_utc={}, **common,
    ) == {}
    # No seat trades that contract any more (roll / disable) -> drop.
    assert retain_unconfirmed_suspects(
        previous_contracts={"NG 11-26"}, tracked_contracts={"NG 12-26"},
        nt_last_tick_utc={"NG 11-26": NOW - timedelta(seconds=20697)}, **common,
    ) == {}


def test_retain_never_duplicates_a_contract_this_probe_confirmed():
    kept = retain_unconfirmed_suspects(
        now_utc=NOW,
        previous_contracts={"NG 11-26", "GC 12-26"},
        confirmed_contracts={"GC 12-26"},
        tracked_contracts={"NG 11-26", "GC 12-26"},
        nt_last_tick_utc={
            "NG 11-26": NOW - timedelta(seconds=900),
            "GC 12-26": NOW - timedelta(seconds=900),
        },
        nt_stale_threshold_s=60.0,
    )
    assert set(kept) == {"NG 11-26"}


# ---------------------------------------------------------------------------
# Executor seam (real executor import -> needs ib_async; runs on the VPS venv).
# ---------------------------------------------------------------------------


@pytest.fixture
def ex_mod():
    pytest.importorskip("ib_async")
    pytest.importorskip("pandas")
    from src.live import executor as mod
    return mod


def _gate_settings(**overrides):
    base = dict(
        ralph_stale_tick_entry_gate_enabled=True,
        ralph_stale_tick_entry_gate_roots="GC,MGC",
        ralph_stale_tick_persistence_probes=2,
        ralph_stale_tick_entry_gate_sustained_freeze_seconds=900.0,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _gate_executor(ex_mod, contract, *, age_s, mode, probes_seen=2):
    ex = object.__new__(ex_mod.StrategyExecutor)
    ex._stale_tick_suspect_roots = {contract.split(" ")[0]}
    ex._stale_tick_suspect_contracts = {contract}
    ex._stale_tick_suspect_contract_counts = {contract: probes_seen}
    ex._stale_tick_suspect_contract_ages = {contract: float(age_s)}
    ex._stale_tick_suspect_contract_modes = {contract: mode}
    ex._stale_tick_last_eval_utc = datetime.now(timezone.utc)
    ex._nt_contract_key_for_strategy = lambda _s: contract
    return ex


def _strategy(sid, instrument):
    return SimpleNamespace(id=sid, instrument_id=instrument, live_instrument_id=None)


def test_frozen_ng_outside_metals_scope_is_blocked(ex_mod, caplog):
    """The 2026-10-08 14:45:17 case: NG 11-26, age 20697s, probes=2."""
    ex = _gate_executor(ex_mod, "NG 11-26", age_s=20697, mode=FREEZE_MODE_FROZEN)
    with caplog.at_level("WARNING"), \
         mock.patch("src.config.get_settings", return_value=_gate_settings()):
        assert ex._stale_tick_entry_block(_strategy(1315, "NG.v.0")) == "stale_tick_suspect"
    assert "stale_tick_entry_gate_block:" in caplog.text
    assert "sustained_freeze" in caplog.text
    assert "would_block" not in caplog.text


def test_unknown_mode_mid_freeze_is_still_blocked(ex_mod):
    ex = _gate_executor(ex_mod, "ZB 12-26", age_s=19778, mode=FREEZE_MODE_UNKNOWN)
    with mock.patch("src.config.get_settings", return_value=_gate_settings()):
        assert ex._stale_tick_entry_block(_strategy(1336, "ZB.v.0")) == "stale_tick_suspect"


def test_intermittent_rty_is_not_blocked(ex_mod, caplog):
    ex = _gate_executor(ex_mod, "RTY 12-26", age_s=400, mode=FREEZE_MODE_INTERMITTENT)
    with caplog.at_level("WARNING"), \
         mock.patch("src.config.get_settings", return_value=_gate_settings()):
        assert ex._stale_tick_entry_block(_strategy(960, "RTY.v.0")) is None
    assert "stale_tick_entry_gate_would_block" in caplog.text
    assert "entry ALLOWED" in caplog.text
    assert "mode=intermittent" in caplog.text


def test_intermittent_verdict_never_gates_out_of_scope_even_when_old(ex_mod):
    ex = _gate_executor(ex_mod, "RTY 12-26", age_s=5000, mode=FREEZE_MODE_INTERMITTENT)
    with mock.patch("src.config.get_settings", return_value=_gate_settings()):
        assert ex._stale_tick_entry_block(_strategy(960, "RTY.v.0")) is None


def test_short_frozen_gap_on_thin_root_stays_observe_only(ex_mod):
    """The #1437 false-block worry: NG overnight labelled frozen at 63-300s."""
    ex = _gate_executor(ex_mod, "NG 11-26", age_s=180, mode=FREEZE_MODE_FROZEN, probes_seen=5)
    with mock.patch("src.config.get_settings", return_value=_gate_settings()):
        assert ex._stale_tick_entry_block(_strategy(1315, "NG.v.0")) is None


def test_gc_short_suspect_is_still_blocked_by_scope(ex_mod):
    ex = _gate_executor(ex_mod, "GC 12-26", age_s=120, mode=FREEZE_MODE_INTERMITTENT)
    with mock.patch("src.config.get_settings", return_value=_gate_settings()):
        assert ex._stale_tick_entry_block(_strategy(936, "GC.v.0")) == "stale_tick_suspect"


def test_wildcard_and_empty_scope_still_fleet_wide_at_any_age(ex_mod):
    for scope in ("*", "", None):
        ex = _gate_executor(ex_mod, "ES 12-26", age_s=90, mode=FREEZE_MODE_INTERMITTENT)
        with mock.patch(
            "src.config.get_settings",
            return_value=_gate_settings(ralph_stale_tick_entry_gate_roots=scope),
        ):
            assert ex._stale_tick_entry_block(_strategy(13, "ES.v.0")) == "stale_tick_suspect", scope


def test_sustained_threshold_zero_restores_metals_only(ex_mod):
    ex = _gate_executor(ex_mod, "NG 11-26", age_s=20697, mode=FREEZE_MODE_FROZEN)
    with mock.patch(
        "src.config.get_settings",
        return_value=_gate_settings(ralph_stale_tick_entry_gate_sustained_freeze_seconds=0),
    ):
        assert ex._stale_tick_entry_block(_strategy(1315, "NG.v.0")) is None


def test_sustained_freeze_still_needs_persistence_and_fresh_eval(ex_mod):
    one_probe = _gate_executor(ex_mod, "NG 11-26", age_s=20697, mode=FREEZE_MODE_FROZEN, probes_seen=1)
    stale_eval = _gate_executor(ex_mod, "NG 11-26", age_s=20697, mode=FREEZE_MODE_FROZEN)
    stale_eval._stale_tick_last_eval_utc = datetime.now(timezone.utc) - timedelta(
        seconds=ex_mod._STALE_TICK_EVAL_MAX_AGE_S + 1
    )
    disabled = _gate_executor(ex_mod, "NG 11-26", age_s=20697, mode=FREEZE_MODE_FROZEN)
    with mock.patch("src.config.get_settings", return_value=_gate_settings()):
        assert one_probe._stale_tick_entry_block(_strategy(1, "NG.v.0")) is None
        assert stale_eval._stale_tick_entry_block(_strategy(1, "NG.v.0")) is None
    with mock.patch(
        "src.config.get_settings",
        return_value=_gate_settings(ralph_stale_tick_entry_gate_enabled=False),
    ):
        assert disabled._stale_tick_entry_block(_strategy(1, "NG.v.0")) is None


def test_settings_missing_sustained_attr_uses_shipped_default(ex_mod):
    ex = _gate_executor(ex_mod, "NG 11-26", age_s=20697, mode=FREEZE_MODE_FROZEN)
    with mock.patch(
        "src.config.get_settings",
        return_value=SimpleNamespace(ralph_stale_tick_entry_gate_enabled=True),
    ):
        assert ex._stale_tick_entry_block(_strategy(1, "NG.v.0")) == "stale_tick_suspect"


def test_exits_are_never_gated(ex_mod):
    """A seat holding a position never reaches the gate, sustained freeze or not."""
    ex = _gate_executor(ex_mod, "NG 11-26", age_s=20697, mode=FREEZE_MODE_FROZEN)
    held = SimpleNamespace(id=1315, instrument_id="NG.v.0", live_instrument_id=None, current_position=1)
    assert asyncio.run(ex.generate_signal(held)) is None
    import inspect
    flatten_src = inspect.getsource(ex_mod.StrategyExecutor._flatten_with_verify)
    assert "_stale_tick_entry_block" not in flatten_src


def test_config_default_and_env_override(monkeypatch):
    from src.config import Settings

    fields = getattr(Settings, "model_fields", None) or Settings.__fields__
    assert float(fields["ralph_stale_tick_entry_gate_sustained_freeze_seconds"].default) == 900.0
    assert {p.strip() for p in fields["ralph_stale_tick_entry_gate_roots"].default.split(",")} == {"GC", "MGC"}

    monkeypatch.setenv("RALPH_STALE_TICK_ENTRY_GATE_ROOTS", "*")
    monkeypatch.setenv("RALPH_STALE_TICK_ENTRY_GATE_SUSTAINED_FREEZE_SECONDS", "0")
    s = Settings()
    assert s.ralph_stale_tick_entry_gate_roots == "*"
    assert s.ralph_stale_tick_entry_gate_sustained_freeze_seconds == 0.0


@pytest.mark.parametrize("raw", ["nan", "inf", "-inf", "NaN", "garbage"])
def test_non_finite_env_threshold_becomes_default_not_disable(monkeypatch, raw):
    from src.config import Settings

    monkeypatch.setenv("RALPH_STALE_TICK_ENTRY_GATE_SUSTAINED_FREEZE_SECONDS", raw)
    assert Settings().ralph_stale_tick_entry_gate_sustained_freeze_seconds == 900.0


def test_non_finite_threshold_on_settings_still_blocks_frozen_ng(ex_mod):
    for bad in (float("nan"), float("inf")):
        ex = _gate_executor(ex_mod, "NG 11-26", age_s=20697, mode=FREEZE_MODE_FROZEN)
        with mock.patch(
            "src.config.get_settings",
            return_value=_gate_settings(ralph_stale_tick_entry_gate_sustained_freeze_seconds=bad),
        ):
            assert ex._stale_tick_entry_block(_strategy(1315, "NG.v.0")) == "stale_tick_suspect", bad


def test_nan_age_on_gate_does_not_crash_and_stays_observe_only(ex_mod):
    ex = _gate_executor(ex_mod, "NG 11-26", age_s=float("nan"), mode=FREEZE_MODE_FROZEN)
    with mock.patch("src.config.get_settings", return_value=_gate_settings()):
        assert ex._stale_tick_entry_block(_strategy(1315, "NG.v.0")) is None


# --- slip-through, driven through the real _check_stale_ticks seam ----------


def _bars_df(pd, last_bar_utc):
    idx = pd.DatetimeIndex([pd.Timestamp(last_bar_utc).tz_localize(None)])
    return pd.DataFrame(
        {"Open": [1.0], "High": [1.0], "Low": [1.0], "Close": [1.0], "Volume": [1]},
        index=idx,
    )


def _seam_executor(ex_mod, ibkr_age_s):
    import pandas as pd

    ex = object.__new__(ex_mod.StrategyExecutor)
    ex.strategies = [SimpleNamespace(id=1315, instrument_id="NG.v.0", live_instrument_id=None)]
    ex._stale_tick_suspect_roots = set()
    ex._stale_tick_suspect_contracts = set()
    ex._stale_tick_suspect_counts = {}
    ex._stale_tick_suspect_contract_counts = {}
    ex._stale_tick_suspect_contract_ages = {}
    ex._stale_tick_suspect_contract_modes = {}
    ex._stale_tick_last_eval_utc = None
    ex._nt_contract_key_for_strategy = lambda s: "NG 11-26"
    ex._ibkr_age = {"s": ibkr_age_s}
    md = mock.MagicMock()
    md.is_ready.return_value = True
    md.get_bars.side_effect = lambda inst, limit=1, include_in_progress=False: _bars_df(
        pd, datetime.now(timezone.utc) - timedelta(seconds=ex._ibkr_age["s"])
    )
    ex.md_feed = md
    return ex


def _probe(ex_mod, ex, rows):
    @contextlib.contextmanager
    def _cm():
        db = mock.MagicMock()
        db.execute.return_value.fetchall.return_value = rows
        yield db

    ex._notify_stale_tick_suspect = mock.AsyncMock()
    settings = SimpleNamespace(
        ralph_stale_tick_detection_enabled=True,
        ralph_stale_tick_nt_threshold_seconds=60.0,
        ralph_stale_tick_ibkr_fresh_max_age_seconds=60.0,
        ralph_stale_tick_persistence_probes=2,
    )
    with mock.patch.object(ex_mod, "get_db", _cm), \
         mock.patch("src.config.get_settings", return_value=settings), \
         mock.patch("src.live._alert_dedup.should_fire", mock.AsyncMock(return_value=False)):
        asyncio.run(ex._check_stale_ticks())


def _hb(age_s):
    return [SimpleNamespace(
        instrument="NG 11-26",
        last_tick_utc=datetime.now(timezone.utc) - timedelta(seconds=age_s),
    )]


def test_inconclusive_probe_keeps_a_frozen_suspect_armed(ex_mod):
    """The 16:19:13 slip: a probe at second :01 saw IBKR's in-progress bar as 61s
    old, returned no finding, and wiped the NG suspect + its probe counter."""
    ex = _seam_executor(ex_mod, ibkr_age_s=30)
    _probe(ex_mod, ex, _hb(26302))
    _probe(ex_mod, ex, _hb(26332))
    assert ex._stale_tick_suspect_contract_counts == {"NG 11-26": 2}

    ex._ibkr_age["s"] = 61  # first second of a new minute: IBKR unproven
    _probe(ex_mod, ex, _hb(26363))
    assert ex._stale_tick_suspect_contracts == {"NG 11-26"}
    assert ex._stale_tick_suspect_contract_counts == {"NG 11-26": 2}  # not reset
    assert ex._stale_tick_suspect_contract_ages["NG 11-26"] == pytest.approx(26363, abs=5)
    assert ex._stale_tick_last_eval_utc is not None

    with mock.patch("src.config.get_settings", return_value=_gate_settings()):
        assert ex._stale_tick_entry_block(_strategy(1315, "NG.v.0")) == "stale_tick_suspect"

    # The next conclusive probe keeps counting from where it was.
    ex._ibkr_age["s"] = 30
    _probe(ex_mod, ex, _hb(26393))
    assert ex._stale_tick_suspect_contract_counts == {"NG 11-26": 3}


def test_inconclusive_probe_never_creates_a_suspect(ex_mod):
    ex = _seam_executor(ex_mod, ibkr_age_s=61)
    _probe(ex_mod, ex, _hb(26302))
    _probe(ex_mod, ex, _hb(26332))
    assert ex._stale_tick_suspect_contracts == set()


def test_carried_suspect_clears_on_fresh_tick_or_missing_heartbeat(ex_mod):
    for clearing_rows in (_hb(5), []):
        ex = _seam_executor(ex_mod, ibkr_age_s=30)
        _probe(ex_mod, ex, _hb(26302))
        _probe(ex_mod, ex, _hb(26332))
        ex._ibkr_age["s"] = 61
        _probe(ex_mod, ex, clearing_rows)
        assert ex._stale_tick_suspect_contracts == set(), clearing_rows
        assert ex._stale_tick_suspect_contract_counts == {}, clearing_rows
        with mock.patch("src.config.get_settings", return_value=_gate_settings()):
            assert ex._stale_tick_entry_block(_strategy(1315, "NG.v.0")) is None
