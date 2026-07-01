"""Regression test for issue #823 — audit replay dropped a legitimate
session-boundary entry, producing a false BT=0 → F_BUG_PHANTOM_TRADES.

Root cause: generate_signals_for_strategy() sliced the broad session window on
the signal bar's START label (`signals.index >= session_start_dt`), but a
base-timeframe bar is labelled at its START while the signal is only actionable
— and the executor only enters (signal_close) — once the bar CLOSES
(start + base_tf). A bar STARTING one bucket before session open but CLOSING at
open is a legitimate live entry (which _signal_is_live_entryable, evaluated at
bar close, already confirms), yet the coarse lower bound dropped it BEFORE that
precise check ran. When it was the day's only signal, BT collapsed to 0 and the
legitimately-executed live trade was mislabelled a phantom.

Live receipt: strat 227 stoch_pop MGC.v.0 15m, 2026-07-01 — the sole daily
signal was the 13:15 UTC bar closing 13:30 = RTH open. Live took it (+$261,
fills real, metals xcheck OK); the audit replayed BT=0.

Fix: pad the broad-window lower bound by one base_tf bucket and let
_signal_is_live_entryable make the precise bar-close decision. The UPPER bound
is unchanged (the near-close trim is intentional, #685/#686).

These tests drive the REAL generate_signals_for_strategy (Verifier-Fidelity),
patching only the data / strategy-registry / freshness seams so the window
logic itself is exercised end-to-end.

Pollution-immune header mirrors the sibling suites (test_586_late_bucket_skip.py):
sibling tests stub sys.modules["pandas"]/["numpy"] with MagicMocks at import
time; drop only those, rebuild only the modules under test.
"""
from __future__ import annotations

import importlib.util
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace


def _drop_if_mocked(mod: str) -> None:
    cur = sys.modules.get(mod)
    if cur is not None and type(cur).__name__ == "MagicMock":
        for key in [k for k in list(sys.modules) if k == mod or k.startswith(mod + ".")]:
            sys.modules.pop(key, None)


# Restore upstream deps FIRST (numpy before pandas), then the src modules THIS
# test drives through the real generate_signals_for_strategy path. The sibling
# polluter (test_bar_export_alert.py) sets these via sys.modules.setdefault(...,
# MagicMock()); dropping the mocked copies lets the real modules load for our
# imports. Its StrategyExecutor was already bound to the mocks at ITS import, so
# dropping them from sys.modules now does not affect the polluter's own tests
# (graduated sibling-pollution gotcha: drop only what YOU import, upstream first).
for _m in ("numpy", "pandas", "src.live.session", "src.strategies"):
    _drop_if_mocked(_m)

import importlib  # noqa: E402

# FORCE-load the real modules into sys.modules NOW (order-independent). Dropping
# a mock only helps if the mock already exists at our collection; the polluter
# may be collected AFTER us and re-`setdefault` a mock. By importing the real
# module here it is present in sys.modules, so the polluter's later
# `setdefault(..., MagicMock())` is a no-op and cannot re-mock it out from under
# generate_signals_for_strategy's lazy `from src.live.session import ...`.
for _m in ("src.live.session", "src.strategies"):
    importlib.import_module(_m)

import pandas as pd  # noqa: E402
import pytest  # noqa: E402


def _load_pma():
    repo_root = Path(__file__).resolve().parents[2]
    script_path = repo_root / "scripts" / "post_market_audit.py"
    spec = importlib.util.spec_from_file_location("post_market_audit", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeStrategyModule:
    """Ignores input data; returns a fixed 15m-indexed signals frame. No
    `required_timeframes` attr → treated as single-timeframe (is_mtf False)."""

    def __init__(self, signals: pd.DataFrame):
        self._signals = signals

    def generate_signals(self, data, params):
        return self._signals


def _one_signal_frame(sig_ts_utc: str) -> pd.DataFrame:
    """A 15m-grid signals frame with a single entry_long True at sig_ts_utc."""
    # A handful of 15m buckets around the RTH-open boundary (13:30 UTC on a
    # summer-EDT date). Index must be a subset of the 1m data index so the
    # function's reindex-to-1m places the signal correctly.
    idx = pd.date_range("2026-07-01 12:45:00", "2026-07-01 15:00:00",
                        freq="15min", tz="UTC")
    el = [t == pd.Timestamp(sig_ts_utc, tz="UTC") for t in idx]
    assert any(el), f"{sig_ts_utc} not on the 15m grid"
    return pd.DataFrame({"entry_long": el, "entry_short": [False] * len(idx)}, index=idx)


def _wide_1m_data() -> pd.DataFrame:
    # >= 50 15m bars after resample (line-284 guard needs >=50): 24h of 1m bars.
    idx = pd.date_range("2026-06-30 20:00:00", "2026-07-01 20:00:00",
                        freq="1min", tz="UTC")
    return pd.DataFrame(
        {"Open": 100.0, "High": 101.0, "Low": 99.0, "Close": 100.5, "Volume": 10.0},
        index=idx,
    )


def _run_replay(monkeypatch, sig_ts_utc: str):
    mod = _load_pma()
    monkeypatch.setattr(mod, "load_combined_data", lambda *a, **k: _wide_1m_data())
    monkeypatch.setattr(mod, "_check_bar_freshness", lambda *a, **k: ("OK", "fresh"))
    import src.strategies as strategies_mod
    monkeypatch.setattr(
        strategies_mod, "get_strategy",
        lambda *_a, **_k: _FakeStrategyModule(_one_signal_frame(sig_ts_utc)),
    )
    entries, note = mod.generate_signals_for_strategy(
        "stoch_pop", "MGC.v.0", {"base_timeframe": "15m", "sl_ticks": 73},
        date(2026, 7, 1),
        # 227's live_strategies row: empty session → RTH default (09:30-16:00 ET
        # = 13:30-20:00 UTC on this EDT date), trading_days Mon-Fri.
        session_start=None, session_end=None, trading_days="Mon,Tue,Wed,Thu,Fri",
    )
    return entries, note


class TestSessionBoundaryBar:
    def test_boundary_bar_closing_at_open_is_retained(self, monkeypatch):
        """#823: bar STARTING 13:15 (< 13:30 open) but CLOSING 13:30 = open is a
        legitimate entry → must be retained (was dropped → false BT=0)."""
        entries, _note = _run_replay(monkeypatch, "2026-07-01 13:15:00")
        assert entries is not None
        assert len(entries) == 1, f"boundary entry must be retained, got {entries}"
        assert entries[0]["action"] == "Buy"
        assert str(entries[0]["time"]).startswith("2026-07-01 13:15")

    def test_bar_closing_before_open_stays_excluded(self, monkeypatch):
        """Guard that the pad widens the lower bound by EXACTLY one bucket, no
        more: a bar STARTING 13:00 (CLOSES 13:15, still before the 13:30 open)
        sits two buckets before open, so it is excluded by the padded lower
        bound itself (13:00 < session_start_dt - base_tf = 13:15) and never
        reaches the entryability mask. Proves the pad does not over-widen to
        admit genuinely pre-open bars. (The complementary case — a bar that
        PASSES the bound but the can_enter mask REJECTS — occurs at the UPPER
        near-close boundary and is covered by the classifier suite's
        test_generate_signals_excludes_non_entryable_close_window, #685/#686.)"""
        entries, _note = _run_replay(monkeypatch, "2026-07-01 13:00:00")
        assert entries == [], f"pre-open bar must stay excluded, got {entries}"

    def test_mid_session_bar_retained_backcompat(self, monkeypatch):
        """Backcompat: an unambiguously in-session bar (14:00 UTC) is retained
        exactly as before the fix."""
        entries, _note = _run_replay(monkeypatch, "2026-07-01 14:00:00")
        assert entries is not None and len(entries) == 1
        assert str(entries[0]["time"]).startswith("2026-07-01 14:00")
